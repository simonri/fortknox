"""The cases lib/bookkeeping/accruals/__tests__/service.test.ts gained at f55bc8614, against the real database; its
older cases are in test_accruals_service.py, test_accruals_service_api02.py and test_accruals_api02.py.

A month is a draft committed together with its own row (engine.commit_accrual_installment), the rest of a schedule one
draft committed together with every pending month (engine.commit_accrual_dissolution); where the TS asserts what those
doors are handed, or answers for them, they are replaced here as it mocked them. Every other case reads the verifikat
and the months the run left.

Not ported (7 of 59): the cases of a database without the two commit functions ("the deploy window", outcome
posted_unclaimed). The functions are engine code here and cannot be missing.
"""

import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.bookkeeping import accruals_service, engine, journal_rpc
from api.bookkeeping.accruals_errors import AccrualReplanInvalidError, is_accrual_error
from api.bookkeeping.accruals_service import AbandonedDraftsResult, cancel_schedules_for_source, dissolve_schedule_now, post_due_installments
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.bookkeeping.service import EntryAlreadyReversedError
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.bookkeeping.journal_fixtures import Calls, replace
from api.tests.fixtures.pg import Seeded, insert_draft_journal_entry, insert_fiscal_period, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


async def seeded(session: AsyncSession, *, is_closed: bool = False) -> Seeded:
  s = await seed_company(session, is_closed=is_closed)
  await insert_accounts(session, s.company_id, s.user_id, "1730", "1790", "1930", "2970", "2990", "3001", "5020", "6310")
  # A schedule names its source invoice (CHECK); the invoice itself is not what these cases read.
  await session.execute(text("ALTER TABLE accrual_schedules DROP CONSTRAINT IF EXISTS accrual_schedules_supplier_invoice_id_fkey"))
  await session.execute(text("ALTER TABLE accrual_schedules DROP CONSTRAINT IF EXISTS accrual_schedules_invoice_id_fkey"))
  return s


async def insert_schedule(
  session: AsyncSession,
  s: Seeded,
  months: list[tuple[str, Any]],
  *,
  direction: str = "expense",
  balance: str = "1730",
  target: str = "6310",
  floor: str = "2026-01-15",
  period_end: str | None = None,
  release_day: int | None = None,
  status: str = "active",
  origin: UUID | None = None,
  source: str | None = None,
) -> str:
  """makeSchedule: an active schedule (6310 against 1730 unless told otherwise) with its pending months. With `origin`
  it is a manual plan from that verifikat."""
  expense = direction == "expense"
  source = None if origin else source or str(uuid4())
  schedule_id = await scalar(
    session,
    """INSERT INTO accrual_schedules (user_id, company_id, direction, source_kind, supplier_invoice_id, invoice_id, balance_account, target_account,
                                      total_amount, period_start, period_end, months, posting_floor_date, release_day, status, description,
                                      origin_journal_entry_id)
       VALUES (:u, :c, :dir, :kind, CAST(:si AS uuid), CAST(:inv AS uuid), :bal, :target, :total, :start, :end, :n, :floor, :day, :status,
               'Försäkring 2026', :origin) RETURNING id::text""",
    u=s.user_id,
    c=s.company_id,
    dir=direction,
    kind="manual" if origin else "invoice",
    si=source if expense else None,
    inv=None if expense else source,
    bal=balance,
    target=target,
    total=sum(a for _, a in months),
    start=date.fromisoformat(months[0][0]),
    end=date.fromisoformat(period_end or months[-1][0]),
    n=len(months),
    floor=date.fromisoformat(floor),
    day=release_day,
    status=status,
    origin=origin,
  )
  for month, amount in months:
    await session.execute(
      text("INSERT INTO accrual_schedule_installments (user_id, company_id, schedule_id, period_month, amount) VALUES (:u, :c, CAST(:s AS uuid), :m, :a)"),
      {"u": s.user_id, "c": s.company_id, "s": schedule_id, "m": date.fromisoformat(month), "a": amount},
    )
  return schedule_id


async def lock_through(session: AsyncSession, s: Seeded, day: str) -> None:
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, bookkeeping_locked_through) VALUES (:c, :u, CAST(:d AS text)::date)"),
    {"c": s.company_id, "u": s.user_id, "d": day},
  )


async def insert_entry(
  session: AsyncSession, s: Seeded, entry_date: str, *, status: str = "posted", number: int = 1, corrects: UUID | None = None, period: UUID | None = None
) -> UUID:
  """A verifikat as the table holds it (replica role: without the doors that would have written it)."""
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  entry_id = await scalar(
    session,
    """INSERT INTO journal_entries (user_id, company_id, fiscal_period_id, voucher_series, voucher_number, entry_date, description, source_type, status,
                                    committed_at, correction_of_id)
       VALUES (:u, :c, :p, 'H', :n, :d, 'Periodisering', :st, :status, now(), :corrects) RETURNING id""",
    u=s.user_id,
    c=s.company_id,
    p=period or s.fiscal_period_id,
    n=number,
    d=date.fromisoformat(entry_date),
    st="correction" if corrects else "accrual",
    status=status,
    corrects=corrects,
  )
  await session.execute(text("SET LOCAL session_replication_role = origin"))
  return entry_id


async def set_months(session: AsyncSession, schedule_id: str, entries: dict[str, UUID | None], *, status: str = "posted") -> None:
  """The months as posted to these verifikat (or cancelled)."""
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  for month, entry in entries.items():
    await session.execute(
      text("""
        UPDATE accrual_schedule_installments
           SET status = :status, journal_entry_id = :je, posted_at = CASE WHEN :status = 'posted' THEN now() END
         WHERE schedule_id = CAST(:s AS uuid) AND period_month = :m
      """),
      {"s": schedule_id, "m": date.fromisoformat(month), "je": entry, "status": status},
    )
  await session.execute(text("SET LOCAL session_replication_role = origin"))


async def month_rows(session: AsyncSession, schedule_id: str) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT id::text, to_char(period_month, 'YYYY-MM-DD') AS period_month, amount, status, last_error FROM accrual_schedule_installments
       WHERE schedule_id = CAST(:s AS uuid) ORDER BY period_month
    """),
    {"s": schedule_id},
  )
  return [dict(r) for r in rows.mappings()]


async def schedule_status(session: AsyncSession, schedule_id: str) -> str:
  return await scalar(session, "SELECT status FROM accrual_schedules WHERE id = CAST(:s AS uuid)", s=schedule_id)


async def booked(session: AsyncSession, s: Seeded) -> list[tuple[str, UUID, list[tuple[str, Decimal, Decimal]]]]:
  """Each posted dissolution in voucher order: its date, its fiscal year and its lines."""
  rows = await session.execute(
    text("""
      SELECT to_char(e.entry_date, 'YYYY-MM-DD'), e.fiscal_period_id, l.account_number, l.debit_amount, l.credit_amount, e.id
        FROM journal_entries e JOIN journal_entry_lines l ON l.journal_entry_id = e.id
       WHERE e.company_id = :c AND e.source_type = 'accrual' AND e.status = 'posted' ORDER BY e.entry_date, e.voucher_number, l.sort_order
    """),
    {"c": s.company_id},
  )
  out: dict[UUID, tuple[str, UUID, list[tuple[str, Decimal, Decimal]]]] = {}
  for day, period, account, debit, credit, entry_id in rows:
    out.setdefault(entry_id, (day, period, []))[2].append((account, debit, credit))
  return list(out.values())


class Doors:
  """The engine doors the service posts through, replaced as the TS mocked them: every draft is "je-new"."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, *, outcome: str = "posted", refused: str | None = None) -> None:
    answer = {"outcome": outcome} if outcome == "not_pending" else {"outcome": outcome, "entry": {"id": "je-new"}}
    raises = RuntimeError(refused) if refused else None
    for name in ("commit_accrual_installment", "commit_accrual_dissolution"):
      monkeypatch.setattr(engine, name, None)
    self.drafts = replace(monkeypatch, engine, "create_draft_entry", returns={"id": "je-new"})
    self.installment = replace(monkeypatch, engine, "commit_accrual_installment", returns=answer, raises=raises)
    self.dissolution = replace(monkeypatch, engine, "commit_accrual_dissolution", returns=answer, raises=raises)
    self.create = replace(monkeypatch, engine, "create_journal_entry", raises=AssertionError("createJournalEntry is no door of this service"))
    self.commit = replace(monkeypatch, engine, "commit_entry", raises=AssertionError("commitEntry is no door of this service"))
    self.reverse = replace(monkeypatch, engine, "reverse_entry", returns={"id": "je-storno"})


def handed(calls: Calls) -> list[tuple[Any, ...]]:
  """The arguments after the session."""
  assert all(k == {} for k in calls.kwargs)
  return [a[1:] for a in calls.args]


def stornoes(calls: Calls) -> list[tuple[str, str | None]]:
  """(verifikat, the storno's date or None for the verifikat's own) of each reverseEntry call."""
  return [(str(a[3]), a[4] if len(a) > 4 else k.get("reversal_date")) for a, k in zip(calls.args, calls.kwargs, strict=True)]


def reversing(monkeypatch: pytest.MonkeyPatch, answers: dict[UUID, Exception]) -> Calls:
  """reverseEntry, refusing these verifikat."""
  calls = Calls()

  async def reverse_entry(*args: Any, **kwargs: Any) -> Any:
    calls.args.append(args)
    calls.kwargs.append(kwargs)
    if error := {str(k): v for k, v in answers.items()}.get(str(args[3])):
      raise error
    return {"id": "je-storno"}

  monkeypatch.setattr(engine, "reverse_entry", reverse_entry)
  return calls


class TestPostDueInstallments:
  async def test_commits_the_draft_together_with_the_month_never_as_a_separate_claim(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    schedule_id = await insert_schedule(session, s, [("2026-01-01", 1000)])
    [month] = await month_rows(session, schedule_id)
    doors = Doors(monkeypatch)
    await post_due_installments(session, s.company_id, user_id=str(s.user_id), today="2026-01-20")
    # The month's own row rides along with the draft: the database posts both or neither.
    assert handed(doors.installment) == [(s.company_id, str(s.user_id), {"id": "je-new"}, month["id"])]
    assert (doors.create.args, doors.commit.args) == ([], [])

  async def test_posts_nothing_and_reverses_nothing_when_another_run_took_the_month_first(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    await insert_schedule(session, s, [("2026-01-01", 1000)])
    doors = Doors(monkeypatch, outcome="not_pending")
    result = await post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-01-20")
    assert (result.posted, result.skipped, result.failed, result.errors) == (0, 1, 0, [])
    # The loser's draft had no voucher number: no storno pair, no second verifikat.
    assert (doors.reverse.args, doors.commit.args) == ([], [])

  async def test_leaves_the_month_pending_with_its_error_when_the_commit_is_refused(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    schedule_id = await insert_schedule(session, s, [("2026-01-01", 1000)])
    doors = Doors(monkeypatch, refused="Bokföringen är låst")
    result = await post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-01-20")
    [month] = await month_rows(session, schedule_id)
    assert (result.posted, result.skipped, result.failed) == (0, 0, 1)
    assert result.errors == [{"installmentId": month["id"], "message": "Bokföringen är låst"}]
    assert doors.reverse.args == []
    assert (month["status"], month["last_error"]) == ("pending", "Bokföringen är låst")

  async def test_stops_starting_months_at_the_deadline_and_counts_what_is_left(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session)
    schedule_id = await insert_schedule(session, s, [("2026-01-01", 1000), ("2026-02-01", 1000), ("2026-03-01", 1000)])
    # The first month takes the run past its deadline.
    clock = iter([1_000.0])
    monkeypatch.setattr(accruals_service, "now_ms", lambda: next(clock, 10_000.0))
    result = await post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-03-20", deadline=5_000)
    assert (result.posted, result.failed, result.skipped, result.deferred) == (1, 0, 0, 2)
    assert len(await booked(session, s)) == 1
    assert [m["status"] for m in await month_rows(session, schedule_id)] == ["posted", "pending", "pending"]


class TestDissolveScheduleNow:
  async def test_posts_one_combined_entry_for_the_remaining_months_committed_together_with_exactly_those_months(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session)
    schedule_id = await insert_schedule(session, s, [("2026-11-01", 1000), ("2026-12-01", 1000)])
    before = await month_rows(session, schedule_id)
    doors = Doors(monkeypatch)
    result = await dissolve_schedule_now(session, s.company_id, s.user_id, schedule_id, today="2026-10-15")
    assert (result.journal_entry_id, result.amount) == ("je-new", 2000)
    entry = doors.drafts.args[0][3]
    assert entry["entry_date"] == "2026-10-15"
    assert (entry["lines"][0]["account_number"], entry["lines"][0]["debit_amount"]) == ("6310", 2000)
    # The months the amount was added up from ride along with the draft: the database posts the verifikat and marks
    # them, or does neither.
    [(company, user, draft, plan)] = handed(doors.dissolution)
    assert (company, user, draft, plan["scheduleId"]) == (s.company_id, s.user_id, {"id": "je-new"}, schedule_id)
    assert sorted(plan["installmentIds"]) == sorted(m["id"] for m in before)
    # No second statement flips the months or completes the schedule (the door, replaced here, does both).
    assert await month_rows(session, schedule_id) == before
    assert await schedule_status(session, schedule_id) == "active"
    assert (doors.create.args, doors.commit.args) == ([], [])

  async def test_posts_nothing_and_reverses_nothing_when_the_pending_months_changed_underneath(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """The cron booked one."""
    s = await seeded(session)
    schedule_id = await insert_schedule(session, s, [("2026-11-01", 1000), ("2026-12-01", 1000)])
    before = await month_rows(session, schedule_id)
    doors = Doors(monkeypatch, outcome="not_pending")
    with pytest.raises(RuntimeError, match="ändrades samtidigt: försök igen"):
      await dissolve_schedule_now(session, s.company_id, s.user_id, schedule_id, today="2026-10-15")
    # No month was flipped to point at a verifikat that then had to be stornoed.
    assert doors.reverse.args == []
    assert await month_rows(session, schedule_id) == before


class TestCancelSchedulesForSource:
  async def test_stornoes_a_posted_month_on_the_credit_date(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """The head assertion of "cancels pending months, reverses posted ones, and cancels the schedule"."""
    s = await seeded(session)
    source = str(uuid4())
    schedule_id = await insert_schedule(session, s, [("2026-01-01", 1000), ("2026-02-01", 1000)], source=source)
    january = await insert_entry(session, s, "2026-01-15")
    await set_months(session, schedule_id, {"2026-01-01": january})
    calls = reversing(monkeypatch, {})
    result = await cancel_schedules_for_source(session, s.company_id, s.user_id, supplier_invoice_id=source, reversal_date="2026-05-01")
    assert (result.cancelled_schedules, result.reversed_entries, result.failed_reversals) == (1, 1, 0)
    assert stornoes(calls) == [(str(january), "2026-05-01")]

  async def test_dates_a_dissolution_from_an_earlier_year_on_its_own_date_not_the_credit_date(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """A storno is numbered and booked in its original's year (BFL 5 kap 5 §, BFNAR 2013:2 p. 2.17-2.18): a 2025
    dissolution credited in 2026 is stornoed on its own date, while the 2026 one takes the credit date."""
    s = await seeded(session)
    year_2025 = await insert_fiscal_period(session, s.user_id, s.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
    source = str(uuid4())
    schedule_id = await insert_schedule(session, s, [("2025-12-01", 1000), ("2026-01-01", 1000), ("2026-06-01", 1000)], source=source)
    december = await insert_entry(session, s, "2025-12-01", period=year_2025)
    january = await insert_entry(session, s, "2026-01-01")
    await set_months(session, schedule_id, {"2025-12-01": december, "2026-01-01": january})
    calls = reversing(monkeypatch, {})
    result = await cancel_schedules_for_source(session, s.company_id, s.user_id, supplier_invoice_id=source, reversal_date="2026-03-10")
    assert (result.cancelled_schedules, result.reversed_entries, result.failed_reversals) == (1, 2, 0)
    assert dict(stornoes(calls)) == {str(december): None, str(january): "2026-03-10"}

  async def _corrected(self, session: AsyncSession, s: Seeded, source: str) -> tuple[str, UUID, UUID]:
    """September's dissolution, stornoed by a rättelse that posted the corrected month as a new verifikat; the
    installment keeps pointing at the original."""
    schedule_id = await insert_schedule(session, s, [("2026-09-01", 1000)], source=source)
    september = await insert_entry(session, s, "2026-09-01", status="reversed", number=1)
    correction = await insert_entry(session, s, "2026-09-01", number=3, corrects=september)
    await set_months(session, schedule_id, {"2026-09-01": september})
    return schedule_id, september, correction

  async def test_stornoes_the_live_correction_of_a_dissolution_corrected_before_the_credit(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    """Crediting the invoice must storno the correction too, or it stays on the interim and the cost account."""
    s = await seeded(session)
    source = str(uuid4())
    schedule_id, september, correction = await self._corrected(session, s, source)
    calls = reversing(monkeypatch, {september: EntryAlreadyReversedError()})
    result = await cancel_schedules_for_source(session, s.company_id, s.user_id, supplier_invoice_id=source, reversal_date="2026-10-14")
    assert (result.cancelled_schedules, result.reversed_entries, result.failed_reversals) == (1, 1, 0)
    assert stornoes(calls)[1:] == [(str(correction), "2026-10-14")]
    assert await schedule_status(session, schedule_id) == "cancelled"

  async def test_leaves_the_schedule_active_when_the_correction_of_a_dissolution_cannot_be_stornoed(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session)
    source = str(uuid4())
    schedule_id, september, correction = await self._corrected(session, s, source)
    reversing(monkeypatch, {september: EntryAlreadyReversedError(), correction: RuntimeError("Bokföringen är låst")})
    result = await cancel_schedules_for_source(session, s.company_id, s.user_id, supplier_invoice_id=source)
    assert (result.cancelled_schedules, result.reversed_entries, result.failed_reversals) == (0, 0, 1)
    # The correction still carries the month.
    assert await schedule_status(session, schedule_id) == "active"
    assert (await month_rows(session, schedule_id))[0]["last_error"] == "Storno vid kreditering misslyckades: Bokföringen är låst"


class TestAccruedIncome:
  """Upplupen intäkt (revenue schedule on 17xx, #62): consulting August-September on a customer invoice dated
  2026-10-15. Its months lie before the invoice month; each posts on its own last day and is never moved by the posting
  floor (the invoice date) or a lock."""

  async def _accrued(self, session: AsyncSession, s: Seeded, months: list[tuple[str, Any]], *, balance: str = "1790") -> str:
    return await insert_schedule(session, s, months, direction="revenue", balance=balance, target="3001", floor="2026-10-15", period_end="2026-10-31")

  async def test_posts_every_month_on_its_last_day_with_dr_17xx_cr_revenue_ignoring_the_invoice_date_floor(self, session: AsyncSession) -> None:
    s = await seeded(session)
    await self._accrued(session, s, [("2026-08-01", 10000), ("2026-09-01", 10000)])
    result = await post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-10-15")
    assert (result.posted, result.failed) == (2, 0)
    # Revenue in its own month, no moms: the output VAT stays on the invoice.
    lines = [("1790", Decimal(10000), Decimal(0)), ("3001", Decimal(0), Decimal(10000))]
    assert await booked(session, s) == [("2026-08-31", s.fiscal_period_id, lines), ("2026-09-30", s.fiscal_period_id, lines)]

  async def test_never_moves_a_month_behind_the_company_lock_date_it_fails_and_stays_pending(self, session: AsyncSession) -> None:
    s = await seeded(session)
    schedule_id = await self._accrued(session, s, [("2026-08-01", 10000)])
    await lock_through(session, s, "2026-08-31")
    result = await post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-10-15")
    assert (result.posted, result.failed) == (0, 1)
    assert result.errors[0]["message"] == (
      "Den upplupna intäkten för 2026-08 ska bokföras 2026-08-31, men datumet ligger inom företagets låsdatum. "
      + "Den flyttas inte till en annan månad: flytta låsdatumet och välj Bokför förfallna, eller kreditera fakturan."
    )
    assert await booked(session, s) == []
    assert (await month_rows(session, schedule_id))[0]["status"] == "pending"

  async def test_keeps_a_29xx_forutbetald_intakt_on_the_invoice_date_floor(self, session: AsyncSession) -> None:
    s = await seeded(session)
    await self._accrued(session, s, [("2026-10-01", 1000)], balance="2970")
    await post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-10-15")
    assert await booked(session, s) == [
      ("2026-10-15", s.fiscal_period_id, [("2970", Decimal(1000), Decimal(0)), ("3001", Decimal(0), Decimal(1000))]),
    ]


class TestAccruedCost:
  """Upplupen kostnad (expense schedule on 29xx): electricity July-September on an invoice dated 2026-10-05."""

  SUMMER = (("2026-07-01", 1000), ("2026-08-01", 1000), ("2026-09-01", 1000))

  async def _accrued(self, session: AsyncSession, s: Seeded, months: list[tuple[str, Any]], *, floor: str = "2026-10-05", source: str | None = None) -> str:
    return await insert_schedule(session, s, months, balance="2990", target="5020", floor=floor, source=source)

  async def test_posts_every_month_on_its_last_day_with_dr_cost_cr_29xx_ignoring_the_invoice_date_floor(self, session: AsyncSession) -> None:
    s = await seeded(session)
    await self._accrued(session, s, [*self.SUMMER])
    result = await post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-10-05")
    assert (result.posted, result.failed) == (3, 0)
    # No moms on the accrual: VAT stays on the invoice date.
    lines = [("5020", Decimal(1000), Decimal(0)), ("2990", Decimal(0), Decimal(1000))]
    assert await booked(session, s) == [(day, s.fiscal_period_id, lines) for day in ("2026-07-31", "2026-08-31", "2026-09-30")]

  async def test_books_a_december_cost_in_the_previous_fiscal_year(self, session: AsyncSession) -> None:
    """On a January invoice."""
    s = await seeded(session)
    year_2025 = await insert_fiscal_period(session, s.user_id, s.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025")
    await self._accrued(session, s, [("2025-12-01", 1000)], floor="2026-01-20")
    await post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-01-20")
    assert [(day, period) for day, period, _ in await booked(session, s)] == [("2025-12-31", year_2025)]

  async def test_never_moves_a_month_behind_the_company_lock_date_it_fails_and_stays_pending(self, session: AsyncSession) -> None:
    s = await seeded(session)
    schedule_id = await self._accrued(session, s, [("2026-07-01", 1000)])
    await lock_through(session, s, "2026-07-31")
    result = await post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-10-05")
    assert (result.posted, result.failed) == (0, 1)
    message = result.errors[0]["message"]
    assert message.startswith("Den upplupna kostnaden för 2026-07 ska bokföras 2026-07-31, ")
    assert "flyttas inte" in message
    assert await booked(session, s) == []
    [month] = await month_rows(session, schedule_id)
    assert (month["status"], month["last_error"]) == ("pending", message)
    assert "låsdatum" in message

  async def test_never_clamps_into_the_next_open_year_when_its_own_year_is_closed_or_missing(self, session: AsyncSession) -> None:
    s = await seeded(session, is_closed=True)
    await insert_fiscal_period(session, s.user_id, s.company_id, period_start=date(2027, 1, 1), period_end=date(2027, 12, 31), name="2027")
    await self._accrued(session, s, [("2026-09-01", 1000)])
    result = await post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-10-05")
    assert (result.posted, result.failed) == (0, 1)
    assert result.errors[0]["message"] == (
      "Den upplupna kostnaden för 2026-09 ska bokföras 2026-09-30, men inget öppet räkenskapsår täcker datumet. "
      + "Den flyttas inte till en annan period: lägg upp räkenskapsåret om det saknas och välj Bokför förfallna, annars kreditera fakturan."
    )
    assert await booked(session, s) == []

  async def test_keeps_a_17xx_schedule_on_the_invoice_date_floor(self, session: AsyncSession) -> None:
    s = await seeded(session)
    await insert_schedule(session, s, [("2026-10-01", 1000)], balance="1790", floor="2026-10-05")
    await post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-10-05")
    assert [day for day, _, _ in await booked(session, s)] == ["2026-10-05"]

  async def test_a_credit_note_cancels_the_schedule_and_stornoes_its_posted_months_on_the_credit_date(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session)
    source = str(uuid4())
    schedule_id = await self._accrued(session, s, [*self.SUMMER], source=source)
    entries = {month: await insert_entry(session, s, month, number=i + 1) for i, (month, _) in enumerate(self.SUMMER)}
    await set_months(session, schedule_id, {**entries})
    calls = reversing(monkeypatch, {})
    result = await cancel_schedules_for_source(session, s.company_id, s.user_id, supplier_invoice_id=source, reversal_date="2026-11-02")
    assert (result.cancelled_schedules, result.reversed_entries, result.failed_reversals) == (1, 3, 0)
    assert dict(stornoes(calls)) == {str(e): "2026-11-02" for e in entries.values()}
    assert await schedule_status(session, schedule_id) == "cancelled"


YEAR = [(f"2026-{m:02d}-01", 1000) for m in range(1, 13)]


class TestReplanRemainingInstallments:
  """Ändra periodisering: the months not yet posted, re-planned. 12 000 over 2026, January posted, February to December
  pending."""

  async def _schedule(self, session: AsyncSession, s: Seeded, *, posted: int = 1, cancelled: bool = False, **over: Any) -> str:
    schedule_id = await insert_schedule(session, s, YEAR, period_end="2026-12-31", **over)
    entry = await insert_entry(session, s, "2026-01-15")
    await set_months(session, schedule_id, {month: entry for month, _ in YEAR[:posted]})
    if cancelled:
      await set_months(session, schedule_id, {month: None for month, _ in YEAR[posted:]}, status="cancelled")
    return schedule_id

  async def _replan(self, session: AsyncSession, s: Seeded, schedule_id: str, change: dict[str, Any], **options: Any) -> OperationOutcome:
    ctx = OperationContext(session=session, company_id=s.company_id, user_id=s.user_id, log=structlog.get_logger("test"))
    return await accruals_service.replan_remaining_installments(ctx, schedule_id, change, **options)

  async def test_dry_run_answers_the_months_before_and_after_on_the_new_release_day_and_writes_nothing(self, session: AsyncSession) -> None:
    s = await seeded(session)
    schedule_id = await self._schedule(session, s)
    before = await month_rows(session, schedule_id)
    outcome = await self._replan(session, s, schedule_id, {"release_day": 14}, dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    preview = outcome.preview
    assert preview["remaining_amount"] == 11000
    assert preview["release_day_after"] == 14
    assert (preview["before"][0]["period_month"], preview["before"][0]["booking_date"]) == ("2026-02-01", "2026-02-01")
    assert len(preview["after"]) == 11
    assert preview["after"][0] == {"period_month": "2026-02-01", "amount": 1000, "booking_date": "2026-02-14"}
    assert await month_rows(session, schedule_id) == before
    assert await scalar(session, "SELECT release_day FROM accrual_schedules WHERE id = CAST(:s AS uuid)", s=schedule_id) is None

  async def test_commits_a_new_end_then_books_the_months_already_due(self, session: AsyncSession) -> None:
    """The TS asserts the payload of the replan_accrual_installments RPC; here the plan it leaves in the table."""
    s = await seeded(session)
    schedule_id = await self._schedule(session, s)
    outcome = await self._replan(session, s, schedule_id, {"period_end": "2026-06-30"}, today="2026-01-20")
    assert (outcome.ok, outcome.dry_run) == (True, False)
    assert outcome.data["posted_now"] == 0
    rows = [(m["period_month"], m["amount"], m["status"]) for m in await month_rows(session, schedule_id)]
    assert rows == [("2026-01-01", 1000, "posted"), *[(f"2026-{m:02d}-01", 2200, "pending") for m in range(2, 7)]]
    stored = await session.execute(
      text("SELECT period_end, months, release_day, status FROM accrual_schedules WHERE id = CAST(:s AS uuid)"), {"s": schedule_id}
    )
    assert tuple(stored.one()) == (date(2026, 6, 30), 6, None, "active")

  async def test_answers_a_conflict_when_the_write_finds_the_plan_changed_underneath(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """replan_accrual_installments, the RPC's port in the service, refuses with the RPC's own text."""
    s = await seeded(session)
    schedule_id = await self._schedule(session, s)
    replace(
      monkeypatch,
      accruals_service,
      "replan_accrual_installments",
      raises=RuntimeError("ACCRUAL_REPLAN_CONFLICT: the months no longer cover the period once or add up to the total"),
    )
    outcome = await self._replan(session, s, schedule_id, {"release_day": 14})
    assert (outcome.ok, outcome.code, outcome.details) == (False, "ACCRUAL_REPLAN_CONFLICT", None)

  @pytest.mark.parametrize(
    ("over", "end", "plan", "refusal"),
    [
      pytest.param({}, "2026-02-28", [("2026-02-01", 1000)], "ACCRUAL_REPLAN_CONFLICT", id="less than the total"),
      pytest.param({}, "2026-03-31", [("2026-02-01", 11000)], "ACCRUAL_REPLAN_CONFLICT", id="a month left out"),
      pytest.param({}, "2026-02-28", [("2026-01-01", 5500), ("2026-02-01", 5500)], "ACCRUAL_REPLAN_CONFLICT", id="a posted month planned again"),
      pytest.param({"cancelled": True}, "2026-02-28", [("2026-02-01", 11000)], "ACCRUAL_REPLAN_CONFLICT", id="cancelled months"),
      pytest.param({"status": "completed"}, "2026-02-28", [("2026-02-01", 11000)], "ACCRUAL_SCHEDULE_NOT_ACTIVE: completed", id="not active"),
      pytest.param({}, "2025-12-31", [("2026-02-01", 11000)], "ACCRUAL_REPLAN_INVALID", id="an end before the start"),
    ],
  )
  async def test_the_write_refuses_a_plan_that_no_longer_fits(
    self, session: AsyncSession, over: dict[str, Any], end: str, plan: list[tuple[str, int]], refusal: str
  ) -> None:
    """Fortknox: the checks of the replan_accrual_installments RPC (python_service), which the TS left to the database."""
    s = await seeded(session)
    schedule_id = await self._schedule(session, s, **over)
    before = await month_rows(session, schedule_id)
    rows = [{"period_month": month, "amount": amount} for month, amount in plan]
    with pytest.raises(journal_rpc.RpcError, match=refusal):
      await accruals_service.replan_accrual_installments(session, s.company_id, schedule_id, s.user_id, end, None, rows)
    assert await month_rows(session, schedule_id) == before

  async def test_a_viewer_may_not_re_plan(self, session: AsyncSession) -> None:
    """Fortknox: the RPC's own role check, answered as FORBIDDEN."""
    s = await seeded(session)
    schedule_id = await self._schedule(session, s)
    await session.execute(text("UPDATE company_members SET role = 'viewer' WHERE company_id = :c"), {"c": s.company_id})
    before = await month_rows(session, schedule_id)
    outcome = await self._replan(session, s, schedule_id, {"release_day": 14})
    assert (outcome.ok, outcome.code) == (False, "FORBIDDEN")
    assert await month_rows(session, schedule_id) == before

  @pytest.mark.parametrize(
    ("over", "change", "code", "reason"),
    [
      pytest.param(None, {}, "ACCRUAL_NOT_FOUND", None, id="a missing schedule"),
      pytest.param({"status": "completed"}, {"release_day": 14}, "ACCRUAL_NOT_ACTIVE", None, id="a completed schedule"),
      pytest.param({"balance": "2990"}, {"release_day": 14}, "ACCRUAL_REPLAN_INVALID", "accrued_cost", id="an upplupen kostnad (29xx expense)"),
      pytest.param({"posted": 12}, {"release_day": 14}, "ACCRUAL_REPLAN_INVALID", "nothing_pending", id="nothing pending"),
      pytest.param({}, {"period_end": "2026-12-31", "release_day": None}, "ACCRUAL_REPLAN_INVALID", "no_change", id="no change"),
      pytest.param({"posted": 3}, {"period_end": "2026-02-28"}, "ACCRUAL_REPLAN_INVALID", "end_before_posted", id="an end before a posted month"),
      pytest.param({"posted": 3}, {"period_end": "2026-03-31"}, "ACCRUAL_REPLAN_INVALID", "no_month_left", id="an end that leaves no unposted month"),
      pytest.param({"cancelled": True}, {"release_day": 14}, "ACCRUAL_REPLAN_INVALID", "cancelled_months", id="a credit still settling (cancelled months)"),
    ],
  )
  async def test_refuses(self, session: AsyncSession, over: dict[str, Any] | None, change: dict[str, Any], code: str, reason: str | None) -> None:
    s = await seeded(session)
    schedule_id = str(uuid4()) if over is None else await self._schedule(session, s, **over)
    before = await month_rows(session, schedule_id)
    outcome = await self._replan(session, s, schedule_id, change, dry_run=True)
    assert (outcome.ok, outcome.code) == (False, code)
    if reason:
      assert outcome.details == {"reason": reason}
    assert await month_rows(session, schedule_id) == before


class TestAccrualReplanInvalidError:
  async def test_carries_its_code_its_reason_and_the_swedish_sentence(self) -> None:
    error = AccrualReplanInvalidError("no_change")
    assert (error.code, error.reason, str(error)) == (
      "ACCRUAL_REPLAN_INVALID",
      "no_change",
      "Inget ändras: välj ett annat slutdatum eller en annan bokföringsdag.",
    )
    assert is_accrual_error(error)


class TestReleaseDay:
  """installmentDueDate and the wait for the release day are in test_accrual_due_date.py and test_accruals_service.py."""

  async def test_posts_the_month_on_its_release_day_once_the_day_has_come(self, session: AsyncSession) -> None:
    s = await seeded(session)
    await insert_schedule(session, s, [("2026-02-01", 1000), ("2026-03-01", 1000)], release_day=14)
    result = await post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-02-20")
    assert (result.posted, result.failed) == (1, 0)
    assert [day for day, _, _ in await booked(session, s)] == ["2026-02-14"]


class TestAManualPlanFollowsItsOriginVerifikat:
  async def _manual(self, session: AsyncSession, s: Seeded, origin_status: str) -> str:
    origin = await insert_entry(session, s, "2026-01-15", status=origin_status, number=90)
    # Not a dissolution: the plan's origin is the user's own verifikat.
    await session.execute(text("SET LOCAL session_replication_role = replica"))
    await session.execute(text("UPDATE journal_entries SET source_type = 'manual' WHERE id = :id"), {"id": origin})
    await session.execute(text("SET LOCAL session_replication_role = origin"))
    return await insert_schedule(session, s, [("2026-01-01", 1000), ("2026-02-01", 1000)], origin=origin)

  async def test_posts_while_the_origin_stands(self, session: AsyncSession) -> None:
    s = await seeded(session)
    await self._manual(session, s, "posted")
    result = await post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-01-20")
    assert (result.posted, result.failed) == (1, 0)
    assert len(await booked(session, s)) == 1

  async def test_books_no_month_once_the_origin_is_reversed_without_a_rattelse(self, session: AsyncSession) -> None:
    s = await seeded(session)
    schedule_id = await self._manual(session, s, "reversed")
    result = await post_due_installments(session, s.company_id, user_id=s.user_id, today="2026-01-20")
    assert (result.posted, result.failed) == (0, 1)
    message = result.errors[0]["message"]
    assert message == (
      "Verifikatet som periodiseringen utgår från är makulerat utan rättelse, så månaden bokförs inte. "
      + "Ångra periodiseringen, och lägg vid behov upp en ny från det verifikat som står kvar."
    )
    assert await booked(session, s) == []
    assert (await month_rows(session, schedule_id))[0]["last_error"] == message


class TestCancelAbandonedAccrualDrafts:
  """The sweep's bounds and the cases of one company are also in test_accrual_abandoned_drafts.py."""

  @pytest.fixture
  def errors(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """log.error is what reaches the error tracker: (message, draftId) of each."""
    logged: list[tuple[str, str]] = []
    monkeypatch.setattr(accruals_service.log, "error", lambda message, **context: logged.append((message, context["draftId"])))
    return logged

  async def _draft(self, session: AsyncSession, s: Seeded, hours: float) -> str:
    entry_id = await insert_draft_journal_entry(session, s, source_type="accrual")
    await session.execute(text("UPDATE journal_entries SET created_at = :t WHERE id = :id"), {"t": self.now - timedelta(hours=hours), "id": entry_id})
    return str(entry_id)

  now = datetime.now(UTC)

  def _cancels(self, monkeypatch: pytest.MonkeyPatch, fails: Callable[[str], bool] = lambda _: False) -> list[tuple[str, str, str]]:
    calls: list[tuple[str, str, str]] = []

    async def cancel_draft_entry(_session: Any, company: Any, user: Any, entry_id: Any) -> dict[str, Any]:
      calls.append((str(company), str(user), str(entry_id)))
      if fails(str(entry_id)):
        raise RuntimeError("connection reset")
      return {"id": entry_id, "status": "cancelled"}

    monkeypatch.setattr(engine, "cancel_draft_entry", cancel_draft_entry)
    return calls

  async def test_cancels_the_drafts_of_every_company_half_an_hour_to_a_week_old_oldest_first_bounded(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, errors: list[tuple[str, str]]
  ) -> None:
    a, b = await seed_company(session), await seed_company(session)
    recent = await self._draft(session, b, 2)
    old = await self._draft(session, a, 30)
    # No live run can still be about to commit a draft half an hour old; a week old, it is left alone.
    await self._draft(session, a, 0.4)
    await self._draft(session, a, 7 * 24 + 1)
    calls = self._cancels(monkeypatch)
    result = await accruals_service.cancel_abandoned_accrual_drafts(session, now=self.now)
    assert result == AbandonedDraftsResult(cancelled=2, failed=0, locked=0)
    # Each draft is cancelled in its own company, through the engine.
    assert calls == [(str(a.company_id), str(a.user_id), old), (str(b.company_id), str(b.user_id), recent)]
    assert errors == []
    # Bounded: the oldest only.
    monkeypatch.setattr(accruals_service, "ABANDONED_DRAFT_BATCH", 1)
    calls.clear()
    assert (await accruals_service.cancel_abandoned_accrual_drafts(session, now=self.now)).cancelled == 1
    assert [c[2] for c in calls] == [old]

  async def test_a_draft_in_a_closed_or_locked_year_is_never_tried_and_is_reported_once_by_the_run_whose_day_it_falls_in(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, errors: list[tuple[str, str]]
  ) -> None:
    closed, locked = await seed_company(session), await seed_company(session)
    drafts = [await self._draft(session, locked, 20), await self._draft(session, closed, 3)]
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": locked.fiscal_period_id})
    await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :id"), {"id": closed.fiscal_period_id})
    calls = self._cancels(monkeypatch)
    result = await accruals_service.cancel_abandoned_accrual_drafts(session, now=self.now)
    assert result == AbandonedDraftsResult(cancelled=0, failed=0, locked=2)
    # enforce_period_lock would refuse the write: no attempt, so no refusal logged by the engine.
    assert calls == []
    assert [draft for _, draft in errors] == drafts
    assert all("closed or locked fiscal year" in message for message, _ in errors)

  async def test_a_cancel_that_fails_is_an_error_once_while_the_draft_is_under_a_day_old_then_tried_again_quietly_for_a_week(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, errors: list[tuple[str, str]]
  ) -> None:
    s = await seed_company(session)
    old, yesterday, new = [await self._draft(session, s, hours) for hours in (72, 20, 1)]
    calls = self._cancels(monkeypatch, lambda draft: draft != new)
    result = await accruals_service.cancel_abandoned_accrual_drafts(session, now=self.now)
    assert result == AbandonedDraftsResult(cancelled=1, failed=2, locked=0)
    assert [c[2] for c in calls] == [old, yesterday, new]
    [(message, draft)] = errors
    assert "could not be cancelled" in message
    assert draft == yesterday

  async def test_throws_when_the_drafts_cannot_be_read_for_the_caller_to_report(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = self._cancels(monkeypatch)
    monkeypatch.setattr(accruals_service, "_ABANDONED_DRAFTS", "SELECT 1/0, :since, :older_than")
    with pytest.raises(RuntimeError, match=re.escape("Failed to look for abandoned accrual drafts: ")):
      await accruals_service.cancel_abandoned_accrual_drafts(session, now=self.now)
    assert calls == []
