"""Port of src/lib/salary/__tests__/correct-run.test.ts (23 cases): the shared salary-run correction orchestration (the
correct route's core, shared with the v1 :correct verb).

The TS queued the run, the status flip, the inserts and the roster on a mock client and mocked reverseEntry,
revokeLinksForRun and syncVacationLedgerForEmployees. Here the run, its posted vouchers and the roster are rows, the
storno is the real engine behind a spy (a case that needs a refusal raises it from the spy, as the TS's
mockImplementationOnce did), a rättelse the real correct_entry wrote, and the link revocation and ledger sync are faked at correct_run's import site. The
order the TS read from the mock (storno, status flip, revoke, insert, copy, sync) is asserted on what each step
finds: the revoke sees the run already corrected and no correction run yet, the sync sees the copied roster. The
copied line is a monthly_salary row: the TS's 'salary' item type is refused by salary_line_items' CHECK."""

import re
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine, storno_service
from api.bookkeeping.service import CannotReverseNonPostedError, EntryAlreadyReversedError
from api.models.user import User
from api.salary import correct_run
from api.salary.calculated_line_items import is_automatic_vacation_line, is_calculated_line
from api.salary.correct_run import CorrectSalaryRunResult
from api.salary.rows import sqlstate
from api.tests.ledger.conftest import insert_period
from api.tests.salary.conftest import (
  count,
  insert_employee,
  insert_line_item,
  insert_row,
  insert_run,
  insert_run_employee,
  refuse,
  rename_table,
  row,
  salary_entry,
  skip_writes,
)
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

WINDOW = {"period_month": 3, "payment_date": "2026-03-25", "voucher_series": "L"}


class Tracker:
  """The TS's trackedSupabase: the order of stornos, revocations and syncs, with per-call overrides of the storno."""

  def __init__(self) -> None:
    self.order: list[str] = []
    self.reverse_calls: list[tuple[Any, Any, str]] = []
    self.reverse_rest: list[tuple[Any, ...]] = []
    self.revoke_calls: list[Any] = []
    self.sync_calls: list[tuple[Any, list[str]]] = []
    self.reverse_overrides: list[BaseException | None] = []
    self.sync_result: dict[str, Any] = {"ok": True}
    self.at_revoke: dict[str, Any] = {}
    self.at_sync: dict[str, Any] = {}
    self.real_reverse: Any = engine.reverse_entry


@pytest.fixture
def tracker(monkeypatch: pytest.MonkeyPatch, session: AsyncSession) -> Tracker:
  t = Tracker()
  real_reverse = t.real_reverse

  async def reverse(s: AsyncSession, company_id: Any, user_id: Any, entry_id: str, *rest: Any) -> Any:
    t.reverse_calls.append((company_id, user_id, entry_id))
    t.reverse_rest.append(rest)
    if t.reverse_overrides:
      override = t.reverse_overrides.pop(0)
      if override is not None:
        raise override
    result = await real_reverse(s, company_id, user_id, entry_id, *rest)
    t.order.append(f"reverse:{entry_id}")
    return result

  async def revoke(s: AsyncSession, salary_run_id: Any) -> None:
    t.order.append("revoke")
    t.revoke_calls.append(salary_run_id)
    t.at_revoke["status"] = (await row(s, "salary_runs", salary_run_id))["status"]
    t.at_revoke["corrections"] = await count(s, "SELECT count(*) FROM salary_runs WHERE corrects_run_id = :r", r=salary_run_id)

  async def sync(s: AsyncSession, company_id: Any, employee_ids: list[str], as_of: str | None = None) -> dict[str, Any]:
    t.order.append("sync")
    t.sync_calls.append((company_id, employee_ids))
    t.at_sync["copied"] = await count(
      s,
      "SELECT count(*) FROM salary_run_employees sre JOIN salary_runs r ON r.id = sre.salary_run_id WHERE r.is_correction AND r.company_id = :c",
      c=company_id,
    )
    return t.sync_result

  monkeypatch.setattr(engine, "reverse_entry", reverse)
  monkeypatch.setattr(correct_run, "revoke_links_for_run", revoke)
  monkeypatch.setattr(correct_run, "sync_vacation_ledger_for_employees", sync)
  return t


async def vouchers(session: AsyncSession, user: User, company: UUID, run_id: UUID, n: int) -> list[str]:
  """n posted salary vouchers of the run: what it booked (salary, avgifter, vacation)."""
  await insert_period(session, company, user.id)
  return [
    str(
      await salary_entry(
        session, company, user.id, run_id, [("7210", 100, 0), ("1930", 0, 100)], voucher_series="L", voucher_number=100 + i, entry_date="2026-03-25"
      )
    )
    for i in range(n)
  ]


async def booked_run(session: AsyncSession, user: User, company: UUID, *, entries: int = 3, status: str = "booked") -> tuple[UUID, list[str]]:
  """The booked original: March 2026 with a February deviation window, its vouchers linked (salary, avgifter,
  vacation; no pension)."""
  run_id = await insert_run(session, company, user.id, status=status, deviation_period_start=_d("2026-02-01"), deviation_period_end=_d("2026-02-28"), **WINDOW)
  ids = await vouchers(session, user, company, run_id, entries) if entries else []
  columns = ["salary_entry_id", "avgifter_entry_id", "vacation_entry_id"][: len(ids)]
  for column, entry_id in zip(columns, ids, strict=True):
    await session.execute(text(f"UPDATE salary_runs SET {column} = :e WHERE id = :r"), {"e": entry_id, "r": run_id})
  return run_id, ids


def _d(value: str) -> Any:
  from datetime import date

  return date.fromisoformat(value)


async def user_correction(session: AsyncSession, user: User, company: UUID, entry_id: str, amount: int = 200) -> str:
  """A storno + rättelse of a run voucher from before the correction refused one: the original is reversed, the pay
  lives on in the rättelse. The run is unlinked while it is written, which is what the refusal reads."""
  lines = [
    {"account_number": "7210", "debit_amount": amount, "credit_amount": 0},
    {"account_number": "1930", "debit_amount": 0, "credit_amount": amount},
  ]
  linked = (await session.execute(text("SELECT id FROM salary_runs WHERE salary_entry_id = CAST(:e AS uuid)"), {"e": entry_id})).scalar_one_or_none()
  await session.execute(text("UPDATE salary_runs SET salary_entry_id = NULL WHERE id = :r"), {"r": linked})
  corrected = (await storno_service.correct_entry(session, company, user.id, entry_id, lines))["corrected"]["id"]
  await session.execute(text("UPDATE salary_runs SET salary_entry_id = CAST(:e AS uuid) WHERE id = :r"), {"e": entry_id, "r": linked})
  return str(corrected)


async def posted_entries(session: AsyncSession, company: UUID, ids: list[str]) -> int:
  return await count(
    session, "SELECT count(*) FROM journal_entries WHERE company_id = :c AND id = ANY(CAST(:ids AS uuid[])) AND status = 'posted'", c=company, ids=ids
  )


async def correct(session: AsyncSession, user: User, company: UUID, run_id: UUID | str, *, dry_run: bool = False) -> CorrectSalaryRunResult:
  return await correct_run.correct_salary_run(session, company_id=company, user_id=user.id, run_id=str(run_id), dry_run=dry_run)


async def correction_runs(session: AsyncSession, run_id: UUID) -> int:
  return await count(session, "SELECT count(*) FROM salary_runs WHERE corrects_run_id = :r", r=run_id)


class TestPreconditions:
  async def test_returns_salary_run_not_found_for_an_unknown_run_and_writes_nothing(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker
  ) -> None:
    # A run of another company is not found: the load is company-scoped.
    other = await make_company(session, user)
    foreign = await insert_run(session, other, user.id, status="booked", **WINDOW)
    result = await correct(session, user, company, foreign)
    assert (result.ok, result.code) == (False, "SALARY_RUN_NOT_FOUND")
    assert tracker.reverse_calls == []
    assert (await row(session, "salary_runs", foreign))["status"] == "booked"
    assert await count(session, "SELECT count(*) FROM salary_runs WHERE is_correction") == 0

  async def test_passes_a_load_error_through_as_db_error_at_stage_load_run(self, session: AsyncSession, user: User, company: UUID, tracker: Tracker) -> None:
    run_id, _ = await booked_run(session, user, company, entries=0)
    await rename_table(session, "salary_runs")
    result = await correct(session, user, company, run_id)
    assert (result.ok, result.code, result.stage) == (False, "DB_ERROR", "load_run")
    assert tracker.reverse_calls == []

  async def test_returns_salary_run_correct_not_booked_with_the_current_status(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker
  ) -> None:
    run_id, _ = await booked_run(session, user, company, status="paid")
    result = await correct(session, user, company, run_id)
    assert (result.ok, result.code, result.details) == (False, "SALARY_RUN_CORRECT_NOT_BOOKED", {"current_status": "paid"})
    assert tracker.reverse_calls == []
    assert tracker.revoke_calls == []
    assert (await row(session, "salary_runs", run_id))["status"] == "paid"
    assert await correction_runs(session, run_id) == 0

  async def test_returns_salary_run_already_corrected_pointing_at_the_live_correction_run(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker
  ) -> None:
    run_id, _ = await booked_run(session, user, company, status="corrected")
    existing = await insert_run(session, company, user.id, is_correction=True, corrects_run_id=run_id, **WINDOW)
    result = await correct(session, user, company, run_id)
    assert (result.ok, result.code) == (False, "SALARY_RUN_ALREADY_CORRECTED")
    assert result.details == {"current_status": "corrected", "correction_run_id": str(existing), "reason": "status_corrected"}
    assert tracker.reverse_calls == []
    assert await correction_runs(session, run_id) == 1


class TestDryRun:
  async def test_returns_the_preview_and_performs_no_writes(self, session: AsyncSession, user: User, company: UUID, tracker: Tracker) -> None:
    run_id, ids = await booked_run(session, user, company)
    result = await correct(session, user, company, run_id, dry_run=True)
    window = {
      "period_year": 2026,
      "period_month": 3,
      "payment_date": "2026-03-25",
      "voucher_series": "L",
      "deviation_period_start": "2026-02-01",
      "deviation_period_end": "2026-02-28",
    }
    assert (result.ok, result.dry_run) == (True, True)
    assert result.preview == {
      "original_run": {"id": str(run_id), "status": "booked", **window},
      "entries_to_reverse": ids,
      "correction_run": {**window, "status": "draft", "is_correction": True, "corrects_run_id": str(run_id)},
    }
    assert tracker.order == []
    assert tracker.reverse_calls == []
    assert tracker.revoke_calls == []
    assert tracker.sync_calls == []
    assert (await row(session, "salary_runs", run_id))["status"] == "booked"
    assert await correction_runs(session, run_id) == 0

  async def test_previews_the_rattelse_that_replaced_a_user_corrected_entry_instead_of_the_reversed_original(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker
  ) -> None:
    run_id, ids = await booked_run(session, user, company)
    rattelse = await user_correction(session, user, company, ids[0])
    before = await count(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=company)
    result = await correct(session, user, company, run_id, dry_run=True)
    assert result.ok is True and result.preview is not None, result
    assert result.preview["entries_to_reverse"] == [rattelse, ids[1], ids[2]]
    assert await count(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c", c=company) == before
    assert await correction_runs(session, run_id) == 0

  async def test_passes_a_failed_verifikat_read_through_as_db_error_at_stage_load_run(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker
  ) -> None:
    run_id, _ = await booked_run(session, user, company)
    await rename_table(session, "journal_entries")
    result = await correct(session, user, company, run_id, dry_run=True)
    assert (result.ok, result.code, result.stage) == (False, "DB_ERROR", "load_run")


class TestLive:
  async def test_stornos_every_entry_flips_the_original_revokes_links_inserts_the_correction_copies_the_roster_syncs_the_ledger_in_order(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker
  ) -> None:
    run_id, ids = await booked_run(session, user, company)
    eid = await insert_employee(session, company, user.id)
    sre = await insert_run_employee(session, company, run_id, eid, monthly_salary=30000, tax_table_number=30, tax_column=1)
    recurring = await insert_row(
      session,
      "employee_recurring_lines",
      {
        "employee_id": eid,
        "company_id": company,
        "user_id": user.id,
        "item_type": "net_deduction_union",
        "description": "Fackavgift",
        "amount": -300,
        "valid_from": _d("2026-01-01"),
      },
    )
    await insert_line_item(
      session,
      company,
      sre,
      item_type="monthly_salary",
      description="Månadslön",
      quantity=1,
      unit_price=30000,
      amount=30000,
      is_taxable=True,
      is_avgift_basis=True,
      is_vacation_basis=True,
      account_number="7210",
      sort_order=1,
      source_recurring_line_id=recurring,
    )

    result = await correct(session, user, company, run_id)

    assert result.ok is True and result.dry_run is False, result
    assert result.original_run_id == str(run_id)
    assert result.reversed_entry_ids == ids
    assert result.warnings == []
    assert result.stamped_at is not None and re.match(r"^\d{4}-\d{2}-\d{2}T", result.stamped_at)
    assert tracker.order == [*(f"reverse:{i}" for i in ids), "revoke", "sync"]
    assert len(tracker.reverse_calls) == 3
    assert tracker.reverse_calls[0] == (company, user.id, ids[0])
    # The option lets each storno past the salary run's reversal hook, which refuses a storno of one verifikat alone.
    assert tracker.reverse_rest == [(None, {"salaryRunCorrection": True})] * 3
    assert tracker.revoke_calls == [str(run_id)]
    assert tracker.sync_calls == [(company, [str(eid)])]
    # The status flip came before the revocation, the correction insert after it, the copy before the sync.
    assert tracker.at_revoke == {"status": "corrected", "corrections": 0}
    assert tracker.at_sync == {"copied": 1}
    assert await count(session, "SELECT count(*) FROM journal_entries WHERE company_id = :c AND reverses_id IS NOT NULL", c=company) == 3

    assert (await row(session, "salary_runs", run_id))["status"] == "corrected"
    # The correction run copies the period, payment date, deviation window and series.
    assert result.correction_run is not None
    correction = await row(session, "salary_runs", result.correction_run["id"])
    assert {k: correction[k] for k in ("company_id", "user_id", "period_year", "period_month", "voucher_series", "is_correction", "notes", "status")} == {
      "company_id": company,
      "user_id": user.id,
      "period_year": 2026,
      "period_month": 3,
      "voucher_series": "L",
      "is_correction": True,
      "notes": "Korrigering av lönekörning 2026-03",
      "status": "draft",
    }
    assert (str(correction["payment_date"]), str(correction["deviation_period_start"]), str(correction["deviation_period_end"])) == (
      "2026-03-25",
      "2026-02-01",
      "2026-02-28",
    )
    assert correction["corrects_run_id"] == run_id
    copied = (await session.execute(text("SELECT * FROM salary_run_employees WHERE salary_run_id = :r"), {"r": correction["id"]})).mappings().one()
    assert (copied["employee_id"], copied["company_id"], copied["monthly_salary"], copied["tax_table_number"]) == (eid, company, 30000, 30)
    line = (await session.execute(text("SELECT * FROM salary_line_items WHERE salary_run_employee_id = :s"), {"s": copied["id"]})).mappings().one()
    assert (line["company_id"], line["item_type"], line["amount"]) == (company, "monthly_salary", 30000)
    assert (line["source_benefit_id"], line["source_recurring_line_id"]) == (None, recurring)

  async def test_skips_an_entry_a_concurrent_call_already_reversed_and_still_counts_it_as_reversed(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker
  ) -> None:
    run_id, ids = await booked_run(session, user, company, entries=2)
    tracker.reverse_overrides = [EntryAlreadyReversedError()]
    result = await correct(session, user, company, run_id)
    assert result.ok is True, result
    assert result.reversed_entry_ids == ids
    assert len(tracker.reverse_calls) == 2
    assert len(tracker.revoke_calls) == 1

  async def test_creates_the_missing_correction_run_when_the_original_is_corrected_but_has_no_child(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker
  ) -> None:
    # An earlier call reversed the entries, flipped the status and revoked the links, then failed on the insert.
    # Nothing in the ledger may be touched again; the draft must simply be created.
    run_id, ids = await booked_run(session, user, company, entries=2, status="corrected")
    result = await correct(session, user, company, run_id)
    assert result.ok is True, result
    assert result.reversed_entry_ids == ids
    assert tracker.reverse_calls == []
    assert tracker.revoke_calls == []
    assert (await row(session, "salary_runs", run_id))["status"] == "corrected"
    assert await correction_runs(session, run_id) == 1

  async def test_resumes_past_entries_an_earlier_attempt_already_reversed(self, session: AsyncSession, user: User, company: UUID, tracker: Tracker) -> None:
    # An earlier call reversed the first entry and then failed further down: the entry is now 'reversed', which the
    # engine reports as CannotReverseNonPostedError. The retry must treat it as done.
    run_id, ids = await booked_run(session, user, company, entries=2)
    await tracker.real_reverse(session, company, user.id, ids[0], salary_run_correction=True)
    with pytest.raises(CannotReverseNonPostedError) as refused:
      await tracker.real_reverse(session, company, user.id, ids[0])
    assert refused.value.currentStatus == "reversed"
    result = await correct(session, user, company, run_id)
    assert result.ok is True, result
    assert result.reversed_entry_ids == ids
    assert len(tracker.reverse_calls) == 2
    assert len(tracker.revoke_calls) == 1

  async def test_stornos_the_posted_rattelse_of_a_user_corrected_entry_so_the_correction_run_does_not_book_the_period_twice(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker
  ) -> None:
    run_id, ids = await booked_run(session, user, company, entries=2)
    rattelse = await user_correction(session, user, company, ids[0])
    result = await correct(session, user, company, run_id)
    assert result.ok is True, result
    assert result.reversed_entry_ids == [ids[0], rattelse, ids[1]]
    assert [c[2] for c in tracker.reverse_calls] == [ids[0], rattelse, ids[1]]
    assert tracker.order.index(f"reverse:{rattelse}") < tracker.order.index("revoke")
    assert await posted_entries(session, company, [ids[0], rattelse, ids[1]]) == 0

  async def test_follows_a_rattelse_of_a_rattelse_down_to_the_verifikat_posted_now(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker
  ) -> None:
    run_id, ids = await booked_run(session, user, company, entries=2)
    first = await user_correction(session, user, company, ids[0])
    second = await user_correction(session, user, company, first, 300)
    result = await correct(session, user, company, run_id)
    assert result.ok is True, result
    assert result.reversed_entry_ids == [ids[0], second, ids[1]]
    assert [c[2] for c in tracker.reverse_calls] == [ids[0], second, ids[1]]

  async def test_stops_as_reversal_failed_on_the_entry_whose_rattelser_cannot_be_read(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    run_id, ids = await booked_run(session, user, company, entries=2)
    tracker.reverse_overrides = [CannotReverseNonPostedError("reversed")]
    real_attempt = correct_run.attempt

    async def attempt(s: AsyncSession, statement: Any, params: Any = None) -> Any:
      broken = "correction_of_id" in str(statement)
      return await real_attempt(s, "SELECT * FROM connection_reset" if broken else statement, None if broken else params)

    monkeypatch.setattr(correct_run, "attempt", attempt)
    result = await correct(session, user, company, run_id)
    assert (result.ok, result.code, sqlstate(result.error)) == (False, "REVERSAL_FAILED", "42P01")
    assert result.details == {"entry_id": ids[0], "reversed_entry_ids": [], "remaining_entry_ids": [ids[1]]}
    assert tracker.revoke_calls == []
    assert (await row(session, "salary_runs", run_id))["status"] == "booked"
    assert await correction_runs(session, run_id) == 0

  async def test_stops_at_the_first_storno_failure_no_status_flip_no_revoke_no_insert(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker
  ) -> None:
    run_id, ids = await booked_run(session, user, company)
    boom = CannotReverseNonPostedError("draft")
    tracker.reverse_overrides = [None, boom]
    result = await correct(session, user, company, run_id)
    assert (result.ok, result.code, result.error) == (False, "REVERSAL_FAILED", boom)
    assert result.details == {"entry_id": ids[1], "reversed_entry_ids": [ids[0]], "remaining_entry_ids": [ids[2]]}
    assert len(tracker.reverse_calls) == 2
    assert tracker.order == [f"reverse:{ids[0]}"]
    assert tracker.revoke_calls == []
    assert (await row(session, "salary_runs", run_id))["status"] == "booked"
    assert await correction_runs(session, run_id) == 0

  async def test_maps_a_unique_index_conflict_on_the_insert_to_salary_run_already_corrected_period_conflict(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker
  ) -> None:
    run_id, ids = await booked_run(session, user, company)
    # The flip answers no row (the TS's { data: null }): the original keeps the period, so the insert hits the
    # period index.
    await skip_writes(session, "salary_runs")
    result = await correct(session, user, company, run_id)
    assert (result.ok, result.code) == (False, "SALARY_RUN_ALREADY_CORRECTED")
    assert result.details == {"current_status": "corrected", "correction_run_id": None, "reason": "period_conflict"}
    # The storno and revoke had already happened (documented partial state).
    assert tracker.order == [*(f"reverse:{i}" for i in ids), "revoke"]
    assert tracker.sync_calls == []

  async def test_passes_any_other_insert_error_through_as_db_error_at_stage_insert_correction_run(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker
  ) -> None:
    run_id, _ = await booked_run(session, user, company)
    await refuse(session, "salary_runs", "BEFORE INSERT", "permission denied", errcode="42501")
    result = await correct(session, user, company, run_id)
    assert (result.ok, result.code, result.stage) == (False, "DB_ERROR", "insert_correction_run")
    assert sqlstate(result.error) == "42501"

  async def test_reports_a_failed_vacation_ledger_sync_as_a_warning_not_a_failure(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker
  ) -> None:
    run_id, _ = await booked_run(session, user, company)
    await insert_run_employee(session, company, run_id, await insert_employee(session, company, user.id))
    tracker.sync_result = {"ok": False, "message": "ledger boom"}
    result = await correct(session, user, company, run_id)
    assert result.ok is True, result
    assert result.warnings == ["vacation ledger sync failed: ledger boom"]


IDENTITY = {"id", "created_at", "updated_at"}


async def rows_of(session: AsyncSession, table: str, column: str, value: Any) -> list[dict[str, Any]]:
  order = "sort_order" if table == "salary_line_items" else "created_at"
  return [dict(r) for r in (await session.execute(text(f"SELECT * FROM {table} WHERE {column} = :v ORDER BY {order}"), {"v": value})).mappings()]


async def roster_run(session: AsyncSession, user: User, company: UUID) -> tuple[UUID, UUID]:
  """A booked run with one calculated roster row: overrides, an engine semesterersättning row, a bonus with
  engångsskatt, saved vacation days and an utlägg line on its claim. Answers the run and the roster row."""
  run_id, _ = await booked_run(session, user, company, entries=1)
  eid = await insert_employee(session, company, user.id)
  sre = await insert_run_employee(
    session,
    company,
    run_id,
    eid,
    tax_table_number=30,
    tax_column=1,
    tax_withheld_override=5000,
    override_reason="Jämkning",
    avgifter_category="vaxa_stod",
    benefits_adjusted=True,
    calculation_breakdown='{"steps": []}',
  )
  claim = await insert_row(
    session,
    "expense_claims",
    {
      "user_id": user.id,
      "company_id": company,
      "description": "Utlägg: tågbiljett",
      "expense_date": _d("2026-03-01"),
      "amount_sek": 640,
      "claimant_name": "Anna",
      "expense_account": "5800",
    },
  )
  await insert_line_item(
    session, company, sre, item_type="bonus", description="Bonus", unit_price=10000, amount=10000, account_number="7010", sort_order=10, one_off_tax_percent=30
  )
  await insert_line_item(
    session,
    company,
    sre,
    item_type="vacation",
    description="Semester, sparade dagar",
    quantity=2,
    amount=0,
    sort_order=20,
    vacation_category="saved",
    vacation_saved_year="2024",
  )
  await insert_line_item(
    session,
    company,
    sre,
    item_type="semesterersattning",
    description="Semesterersättning",
    amount=2400,
    is_vacation_basis=False,
    sort_order=50,
    calculation_source="vacation_compensation",
  )
  await insert_line_item(
    session,
    company,
    sre,
    item_type="expense_reimbursement",
    description="Utlägg: tågbiljett",
    amount=640,
    is_taxable=False,
    is_avgift_basis=False,
    is_vacation_basis=False,
    account_number="2820",
    sort_order=60,
    source_expense_claim_id=claim,
  )
  return run_id, sre


async def corrected_lines(session: AsyncSession, user: User, company: UUID, run_id: UUID) -> tuple[dict[str, Any], list[dict[str, Any]]]:
  result = await correct(session, user, company, run_id)
  assert result.ok is True and result.correction_run is not None, result
  assert result.warnings == []
  (copied,) = await rows_of(session, "salary_run_employees", "salary_run_id", UUID(str(result.correction_run["id"])))
  return copied, await rows_of(session, "salary_line_items", "salary_run_employee_id", copied["id"])


class TestRosterCopy:
  async def test_copies_every_column_except_identity_timestamps_the_parent_link_and_the_calculation_proof(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker
  ) -> None:
    run_id, sre = await roster_run(session, user, company)
    original, original_lines = await row(session, "salary_run_employees", sre), await rows_of(session, "salary_line_items", "salary_run_employee_id", sre)
    copied, lines = await corrected_lines(session, user, company, run_id)
    # The proof approve and book check stays behind: the correction must be calculated before it can be booked.
    assert original["calculation_breakdown"] is not None
    assert copied["calculation_breakdown"] is None
    skip = IDENTITY | {"salary_run_id", "calculation_breakdown"}
    assert {k: v for k, v in copied.items() if k not in skip} == {k: v for k, v in original.items() if k not in skip}
    assert copied["tax_withheld_override"] == 5000
    assert len(lines) == 4
    skip = IDENTITY | {"salary_run_employee_id", "source_expense_claim_id"}
    assert [{k: v for k, v in li.items() if k not in skip} for li in lines] == [{k: v for k, v in li.items() if k not in skip} for li in original_lines]
    assert {li["id"] for li in lines}.isdisjoint({li["id"] for li in original_lines})
    by_type = {li["item_type"]: li for li in lines}
    assert by_type["semesterersattning"]["calculation_source"] == "vacation_compensation"
    assert by_type["bonus"]["one_off_tax_percent"] == 30
    assert (by_type["vacation"]["vacation_category"], by_type["vacation"]["vacation_saved_year"]) == ("saved", "2024")

  async def test_leaves_the_copied_utlagg_line_without_its_claim_link(self, session: AsyncSession, user: User, company: UUID, tracker: Tracker) -> None:
    run_id, sre = await roster_run(session, user, company)
    _, lines = await corrected_lines(session, user, company, run_id)
    utlagg = next(li for li in lines if li["item_type"] == "expense_reimbursement")
    assert (utlagg["amount"], utlagg["account_number"], utlagg["source_expense_claim_id"]) == (640, "2820", None)
    # The claim stays on the original's line (unique index).
    assert (await rows_of(session, "salary_line_items", "salary_run_employee_id", sre))[3]["source_expense_claim_id"] is not None

  async def test_drops_the_originals_cached_default_accounts_and_keeps_overrides(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker
  ) -> None:
    run_id, _ = await booked_run(session, user, company, entries=1)
    sre = await insert_run_employee(session, company, run_id, await insert_employee(session, company, user.id, employment_type="company_owner"))
    for order, (item_type, account) in enumerate(
      [
        ("hourly_salary", "7210"),  # the bug: cached without the owner's type
        ("unpaid_leave", "7220"),  # cached with it
        ("bonus", "7010"),  # a deliberate override
        ("expense_reimbursement", "2820"),  # utlägg on its claim's account
      ]
    ):
      await insert_line_item(session, company, sre, item_type=item_type, account_number=account, sort_order=order)
    _, lines = await corrected_lines(session, user, company, run_id)
    assert {li["item_type"]: li["account_number"] for li in lines} == {
      "hourly_salary": None,
      "unpaid_leave": None,
      "bonus": "7010",
      "expense_reimbursement": "2820",
    }

  async def test_copies_the_engine_semesterersattning_row_as_engine_owned(self, session: AsyncSession, user: User, company: UUID, tracker: Tracker) -> None:
    run_id, _ = await roster_run(session, user, company)
    _, lines = await corrected_lines(session, user, company, run_id)
    # A recalculation deletes the engine's row by this provenance and derives it again; without it the copy would be
    # both kept as manual pay and derived again: semesterersättning twice.
    assert is_automatic_vacation_line(next(li for li in lines if li["item_type"] == "semesterersattning")) is True
    assert [li["item_type"] for li in lines if not is_calculated_line(li)] == ["bonus", "vacation", "expense_reimbursement"]

  @pytest.mark.parametrize("failing", ["the roster read", "the roster insert", "the line insert"])
  async def test_fails_on_an_error_and_removes_the_half_copied_correction_run_so_a_retry_resumes(
    self, session: AsyncSession, user: User, company: UUID, tracker: Tracker, failing: str
  ) -> None:
    run_id, _ = await roster_run(session, user, company)
    if failing == "the roster read":
      # Only the read names the join on employees.
      await rename_table(session, "employees")
    else:
      await refuse(session, "salary_run_employees" if failing == "the roster insert" else "salary_line_items", "BEFORE INSERT", "insert failed")
    result = await correct(session, user, company, run_id)
    assert (result.ok, result.code, result.stage) == (False, "DB_ERROR", "copy_roster")
    assert sqlstate(result.error) == ("42P01" if failing == "the roster read" else "P0001")
    assert (await row(session, "salary_runs", run_id))["status"] == "corrected"
    assert await correction_runs(session, run_id) == 0
    assert tracker.sync_calls == []
