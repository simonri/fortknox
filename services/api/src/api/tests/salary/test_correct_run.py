"""Port of src/lib/salary/__tests__/correct-run.test.ts (13 cases): the shared salary-run correction orchestration (the
correct route's core, shared with the v1 :correct verb).

The TS queued the run, the status flip, the inserts and the roster on a mock client and mocked reverseEntry,
revokeLinksForRun and syncVacationLedgerForEmployees. Here the run, its posted vouchers and the roster are rows, the
storno is the real engine behind a spy (a case that needs a refusal raises it from the spy, as the TS's
mockImplementationOnce did), and the link revocation and ledger sync are faked at correct_run's import site. The
order the TS read from the mock (storno, status flip, revoke, insert, copy, sync) is asserted on what each step
finds: the revoke sees the run already corrected and no correction run yet, the sync sees the copied roster. The
copied line is a monthly_salary row: the TS's 'salary' item type is refused by salary_line_items' CHECK."""

import re
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine
from api.bookkeeping.service import CannotReverseNonPostedError, EntryAlreadyReversedError
from api.models.user import User
from api.salary import correct_run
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

  async def reverse(s: AsyncSession, company_id: Any, user_id: Any, entry_id: str, **options: Any) -> Any:
    t.reverse_calls.append((company_id, user_id, entry_id))
    if t.reverse_overrides:
      override = t.reverse_overrides.pop(0)
      if override is not None:
        raise override
    result = await real_reverse(s, company_id, user_id, entry_id, **options)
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
    assert (line["company_id"], line["item_type"], line["amount"], line["account_number"]) == (company, "monthly_salary", 30000, "7210")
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
