"""Port of src/lib/bookkeeping/__tests__/accrual-installment-commit.test.ts (14, bookkeeping.delta.08).

commitAccrualInstallment() and commitAccrualDissolution(): the engine doors that post a periodisering month's verifikat
and mark the month posted (commit_accrual_installment, migration 20261113020117), or post the one verifikat for the
rest of a schedule and mark every pending month (commit_accrual_dissolution, migration 20261112181809), each in one
database transaction. Also pinned here: the generic commit (commitEntry) and createJournalEntry refuse a periodisering
draft, which only these doors post.

Fortknox: both RPCs are python_service (db_objects.csv): the doors run them in the engine's own transaction, so these
cases assert outcomes on real Postgres (the verifikat, the months, the cancelled draft, the events) where the TS
asserted the RPC payloads of a mocked client. The doors came early with bookkeeping.delta.18; AccrualDraftPostedByScheduleError
and the generic commit's refusal come with bookkeeping.delta.20 (engine.ts and errors.ts at f55bc8614): those cases wait
on it. Not ported (4 of 14), because there is no PostgREST function that can be missing or answer an empty row set: "a
database without the function yet (PGRST202)", "a fallback commit that fails leaves the draft cancelled", "42883 is a
failure inside the function, not a missing deploy" and "an answer without an outcome is an error". Of "only PGRST202
posts the draft the old way; any other refusal cancels it and throws" the refusal half is ported.
"""

import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import engine
from api.bookkeeping.service import BookkeepingDatabaseError
from api.common.error_messages import get_error_message
from api.common.errors import error_response
from api.tests.bookkeeping.engine_api05 import record_events, seeded
from api.tests.fixtures.pg import Seeded
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DELTA_20 = "src/lib/bookkeeping/engine.ts and errors.ts: the generic commit refuses an accrual draft (bookkeeping.delta.20)"
ACCOUNTS = ("6310", "1730")


async def schedule(session: AsyncSession, s: Seeded, months: list[str]) -> tuple[UUID, list[UUID]]:
  """An expense schedule (1730 against 6310) with one pending 1000 kr month per entry of `months`. Its source invoice is
  not part of what the doors read, so its foreign key is dropped (the dissolution updates the schedule, which would check it again)."""
  schedule_id = uuid4()
  await session.execute(text("ALTER TABLE accrual_schedules DROP CONSTRAINT IF EXISTS accrual_schedules_supplier_invoice_id_fkey"))
  await session.execute(text("SET LOCAL session_replication_role = replica"))
  await session.execute(
    text("""
      INSERT INTO accrual_schedules (id, user_id, company_id, direction, supplier_invoice_id, balance_account, target_account,
                                     total_amount, period_start, period_end, months, status)
      VALUES (:id, :u, :c, 'expense', :si, '1730', '6310', :total, DATE '2026-01-01', DATE '2026-12-31', :n, 'active')
    """),
    {"id": schedule_id, "u": s.user_id, "c": s.company_id, "si": uuid4(), "total": 1000 * len(months), "n": len(months)},
  )
  ids: list[UUID] = []
  for month in months:
    installment_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO accrual_schedule_installments (id, user_id, company_id, schedule_id, period_month, amount, status)
        VALUES (:id, :u, :c, :s, CAST(:m AS text)::date, 1000, 'pending')
      """),
      {"id": installment_id, "u": s.user_id, "c": s.company_id, "s": schedule_id, "m": month},
    )
    ids.append(installment_id)
  await session.execute(text("SET LOCAL session_replication_role = origin"))
  return schedule_id, ids


def accrual_input(s: Seeded, schedule_id: UUID, amount: int = 1000) -> dict[str, Any]:
  return {
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": "2026-03-01",
    "description": "Periodisering 2026-03",
    "source_type": "accrual",
    "source_id": str(schedule_id),
    "voucher_series": "A",
    "lines": [
      {"account_number": "6310", "debit_amount": amount, "credit_amount": 0},
      {"account_number": "1730", "debit_amount": 0, "credit_amount": amount},
    ],
  }


async def draft(session: AsyncSession, s: Seeded, schedule_id: UUID, amount: int = 1000) -> dict[str, Any]:
  return await engine.create_draft_entry(session, s.company_id, s.user_id, accrual_input(s, schedule_id, amount))


async def entry_state(session: AsyncSession, entry_id: str) -> tuple[str, int]:
  row = (await session.execute(text("SELECT status, voucher_number FROM journal_entries WHERE id = :id"), {"id": entry_id})).one()
  return row[0], row[1]


async def months(session: AsyncSession, ids: list[UUID]) -> list[tuple[str, str | None]]:
  rows = await session.execute(
    text("SELECT status, journal_entry_id::text FROM accrual_schedule_installments WHERE id = ANY(:ids) ORDER BY period_month"), {"ids": ids}
  )
  return [(r[0], r[1]) for r in rows]


class TestCommitAccrualInstallment:
  async def test_sends_the_month_and_its_draft_to_the_one_function_then_announces_the_posted_verifikat(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session, *ACCOUNTS)
    schedule_id, (month,) = await schedule(session, s, ["2026-03-01"])
    d = await draft(session, s, schedule_id)
    emitted = record_events(monkeypatch)

    result = await engine.commit_accrual_installment(session, s.company_id, s.user_id, d, str(month))

    assert result["outcome"] == "posted"
    assert (result["entry"]["id"], result["entry"]["status"]) == (d["id"], "posted")
    # The function did both halves: the month is posted with the verifikat, the draft was not cancelled.
    assert await months(session, [month]) == [("posted", d["id"])]
    assert [kind for kind, _ in emitted.events] == ["journal_entry.committed"]

  async def test_a_month_another_run_took_first_the_draft_is_cancelled_nothing_is_posted_or_announced(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session, *ACCOUNTS)
    schedule_id, (month,) = await schedule(session, s, ["2026-03-01"])
    await session.execute(text("UPDATE accrual_schedule_installments SET status = 'cancelled' WHERE id = :id"), {"id": month})
    d = await draft(session, s, schedule_id)
    emitted = record_events(monkeypatch)

    result = await engine.commit_accrual_installment(session, s.company_id, s.user_id, d, str(month))

    assert result == {"outcome": "not_pending"}
    assert await entry_state(session, d["id"]) == ("cancelled", 0)
    assert emitted.events == []

  async def test_a_refused_commit_cancels_the_draft_and_throws_nothing_was_numbered(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    """The TS refused with a locked period (P0001) on a mock; on Postgres the lock would refuse the cancel too, so the
    function's own refusal stands in: the month is 1000, the draft voucher 500."""
    s = await seeded(session, *ACCOUNTS)
    schedule_id, (month,) = await schedule(session, s, ["2026-03-01"])
    d = await draft(session, s, schedule_id, amount=500)
    emitted = record_events(monkeypatch)

    with pytest.raises(BookkeepingDatabaseError):
      await engine.commit_accrual_installment(session, s.company_id, s.user_id, d, str(month))

    assert await entry_state(session, d["id"]) == ("cancelled", 0)
    assert await months(session, [month]) == [("pending", None)]
    assert emitted.events == []


class TestCommitAccrualDissolution:
  async def test_sends_the_schedule_the_months_its_amount_was_added_up_from_and_the_draft_to_the_one_function(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session, *ACCOUNTS)
    schedule_id, ids = await schedule(session, s, ["2026-11-01", "2026-12-01"])
    d = await draft(session, s, schedule_id, amount=2000)
    emitted = record_events(monkeypatch)

    result = await engine.commit_accrual_dissolution(
      session, s.company_id, s.user_id, d, {"scheduleId": str(schedule_id), "installmentIds": [str(i) for i in ids]}
    )

    assert result["outcome"] == "posted"
    assert (result["entry"]["id"], result["entry"]["status"]) == (d["id"], "posted")
    # The months and the schedule are the function's to write.
    assert await months(session, ids) == [("posted", d["id"]), ("posted", d["id"])]
    assert [kind for kind, _ in emitted.events] == ["journal_entry.committed"]

  async def test_the_pending_months_changed_underneath_the_draft_is_cancelled_nothing_is_posted_or_announced(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    s = await seeded(session, *ACCOUNTS)
    schedule_id, ids = await schedule(session, s, ["2026-11-01", "2026-12-01"])
    await session.execute(text("UPDATE accrual_schedule_installments SET status = 'cancelled' WHERE id = :id"), {"id": ids[1]})
    d = await draft(session, s, schedule_id, amount=2000)
    emitted = record_events(monkeypatch)

    result = await engine.commit_accrual_dissolution(
      session, s.company_id, s.user_id, d, {"scheduleId": str(schedule_id), "installmentIds": [str(i) for i in ids]}
    )

    assert result == {"outcome": "not_pending"}
    assert await entry_state(session, d["id"]) == ("cancelled", 0)
    assert emitted.events == []

  async def test_any_refusal_cancels_the_draft_and_throws(self, session: AsyncSession) -> None:
    """The refusal half of "only PGRST202 posts the draft the old way; any other refusal cancels it and throws": the
    pending months add up to 2000, the draft voucher to 1000."""
    s = await seeded(session, *ACCOUNTS)
    schedule_id, ids = await schedule(session, s, ["2026-11-01", "2026-12-01"])
    d = await draft(session, s, schedule_id, amount=1000)

    with pytest.raises(BookkeepingDatabaseError):
      await engine.commit_accrual_dissolution(session, s.company_id, s.user_id, d, {"scheduleId": str(schedule_id), "installmentIds": [str(i) for i in ids]})

    assert await entry_state(session, d["id"]) == ("cancelled", 0)
    assert await months(session, ids) == [("pending", None), ("pending", None)]


async def unmarkable(session: AsyncSession, month: UUID) -> None:
  """The month's update to posted silently writes nothing."""
  await session.execute(
    text(f"""
      CREATE FUNCTION pg_temp.skip_month() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN IF NEW.id = '{month}' AND NEW.status = 'posted' THEN RETURN NULL; END IF; RETURN NEW; END $$
    """)
  )
  await session.execute(text("CREATE TRIGGER aa_skip_month BEFORE UPDATE ON accrual_schedule_installments FOR EACH ROW EXECUTE FUNCTION pg_temp.skip_month()"))


class TestAMonthThatCannotBeMarked:
  """Two cases of tests/pg/accrual-installment-commit.pg.test.ts: the refusal comes after the voucher was numbered."""

  async def test_takes_the_voucher_down_with_it(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session, *ACCOUNTS)
    schedule_id, (month,) = await schedule(session, s, ["2026-03-01"])
    d = await draft(session, s, schedule_id)
    await unmarkable(session, month)
    emitted = record_events(monkeypatch)

    with pytest.raises(BookkeepingDatabaseError, match="could not be marked posted"):
      await engine.commit_accrual_installment(session, s.company_id, s.user_id, d, str(month))

    assert await entry_state(session, d["id"]) == ("cancelled", 0)
    assert await months(session, [month]) == [("pending", None)]
    assert emitted.events == []

  async def test_takes_the_dissolution_and_the_other_months_down_with_it(self, session: AsyncSession) -> None:
    s = await seeded(session, *ACCOUNTS)
    schedule_id, ids = await schedule(session, s, ["2026-11-01", "2026-12-01"])
    d = await draft(session, s, schedule_id, amount=2000)
    await unmarkable(session, ids[1])

    with pytest.raises(BookkeepingDatabaseError, match="1 of 2 months could be marked posted"):
      await engine.commit_accrual_dissolution(session, s.company_id, s.user_id, d, {"scheduleId": str(schedule_id), "installmentIds": [str(i) for i in ids]})

    assert await entry_state(session, d["id"]) == ("cancelled", 0)
    assert await months(session, ids) == [("pending", None), ("pending", None)]


class TestTheGenericCommitRefusesAPeriodiseringDraft:
  @pytest.mark.needs_stub(DELTA_20)
  async def test_commit_entry_a_draft_with_source_type_accrual_is_refused_before_anything_is_posted(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.bookkeeping.service import AccrualDraftPostedByScheduleError

    s = await seeded(session, *ACCOUNTS)
    schedule_id, _ = await schedule(session, s, ["2026-03-01"])
    d = await draft(session, s, schedule_id)
    emitted = record_events(monkeypatch)

    with pytest.raises(AccrualDraftPostedByScheduleError) as failure:
      await engine.commit_entry(session, s.company_id, s.user_id, d["id"])

    assert failure.value.journalEntryId == d["id"]
    # No voucher number drawn, nothing written, the draft left for its schedule.
    assert await entry_state(session, d["id"]) == ("draft", 0)
    assert emitted.events == []

  async def test_commit_entry_any_other_draft_is_committed_as_before(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    s = await seeded(session, *ACCOUNTS)
    d = await engine.create_draft_entry(session, s.company_id, s.user_id, {**accrual_input(s, uuid4()), "source_type": "manual", "source_id": None})
    emitted = record_events(monkeypatch)

    entry = await engine.commit_entry(session, s.company_id, s.user_id, d["id"])

    assert (entry["id"], entry["status"]) == (d["id"], "posted")
    assert entry["voucher_number"] > 0
    assert [kind for kind, _ in emitted.events] == ["journal_entry.committed"]

  @pytest.mark.needs_stub(DELTA_20)
  async def test_create_journal_entry_a_periodisering_input_is_refused_before_a_draft_is_written(self, session: AsyncSession) -> None:
    from api.bookkeeping.service import AccrualDraftPostedByScheduleError

    s = await seeded(session, *ACCOUNTS)
    schedule_id = uuid4()

    with pytest.raises(AccrualDraftPostedByScheduleError):
      await engine.create_journal_entry(session, s.company_id, s.user_id, accrual_input(s, schedule_id))

    written = await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": s.company_id})
    assert written.scalar_one() == 0

  @pytest.mark.needs_stub(DELTA_20)
  async def test_the_refusal_answers_409_with_the_swedish_sentence(self) -> None:
    from api.bookkeeping.service import AccrualDraftPostedByScheduleError

    response = error_response(AccrualDraftPostedByScheduleError("draft-1"))
    body = json.loads(bytes(response.body))

    assert response.status_code == 409
    assert body["error"]["code"] == "ACCRUAL_DRAFT_POSTED_BY_SCHEDULE"
    assert body["error"]["message"].startswith("Periodiseringens verifikat bokförs av periodiseringen själv")
    assert body["error"]["details"] == {"journal_entry_id": "draft-1"}
    # The same sentence wherever the error is shown, never the English class message.
    assert get_error_message(AccrualDraftPostedByScheduleError("draft-1")) == body["error"]["message"]
