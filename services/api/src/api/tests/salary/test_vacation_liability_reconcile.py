"""Port of src/lib/salary/__tests__/vacation-liability-reconcile.test.ts (12 cases): "Stäm av semesterlöneskuld per datum"
and the method switch, and the remeasurement's own-voucher exclusion that keeps a resumed run booking stable. The TS mocked
the posting port, the period lock and every table; here the vouchers post through the engine on real rows."""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.bookkeeping import posting_port
from api.bookkeeping.fiscal_year_service import OperationContext, OperationOutcome
from api.public_v1 import service as public_v1
from api.reports import vacation_liability
from api.salary import vacation_liability_reconcile, vacation_liability_remeasure
from api.salary.semesterberedning import booked_vacation_balances
from api.salary.vacation_liability_reconcile import reconcile_vacation_liability, set_vacation_liability_method
from api.salary.vacation_liability_remeasure import plan_vacation_liability_remeasure
from api.tests.salary import vacation_liability_books
from api.tests.salary.conftest import count, insert_run, row, salary_entry
from api.tests.salary.vacation_liability_books import Books, books
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["books"]

pytestmark = pytest.mark.asyncio

TODAY = "2026-10-27"
AS_OF = "2026-10-25"


class Reconciling:
  """The books on 2026-10-27 with Anna's share of 2920/2940 known, and every request the posting port received."""

  def __init__(self, books: Books) -> None:
    self.books, self.session, self.company = books, books.session, books.company
    self.ctx = OperationContext(session=books.session, company_id=books.company, user_id=books.user.id, log=structlog.get_logger("test"))
    self.posted: list[dict[str, Any]] = []

  async def reconcile(self, as_of: str = AS_OF, *, dry_run: bool = False) -> OperationOutcome:
    return await reconcile_vacation_liability(self.ctx, as_of, dry_run=dry_run)

  async def vouchers(self) -> int:
    return await count(self.session, "SELECT count(*) FROM journal_entries WHERE company_id = :c AND source_type = 'salary_payment'", c=self.company)

  async def remeasurements(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT id FROM vacation_liability_remeasurements WHERE company_id = :c"), {"c": self.company})
    return [await row(self.session, "vacation_liability_remeasurements", i) for i in rows.scalars().all()]

  async def method(self) -> str:
    sql = "SELECT salary_vacation_liability_method FROM company_settings WHERE company_id = :c"
    return str((await self.session.execute(text(sql), {"c": self.company})).scalar_one())

  async def wrote_nothing(self) -> bool:
    return (await self.vouchers(), await self.remeasurements(), self.posted) == (0, [], [])


@pytest.fixture(autouse=True)
def seeded_in_the_year_of_today(monkeypatch: pytest.MonkeyPatch) -> None:
  """`books` opens the fiscal year of its today, which must hold AS_OF."""
  monkeypatch.setattr(vacation_liability_books, "today_iso_stockholm", lambda: TODAY)


@pytest.fixture
def on(books: Books, monkeypatch: pytest.MonkeyPatch) -> Reconciling:
  on = Reconciling(books)
  post = posting_port.post_journal_entry

  async def spy(session: AsyncSession, company_id: Any, user_id: Any, *, event: Any, input_: Any, **kwargs: Any) -> Any:
    entry = await post(session, company_id, user_id, event=event, input_=input_, **kwargs)
    on.posted.append({"event": event(), "input": input_})
    return entry

  async def booked_spec(session: AsyncSession, company_id: Any, as_of: str) -> dict[str, Any]:
    share = {"accrued_amount": 10000, "accrued_avgifter": 3142, "liability_change_account": "7290"}
    return {"rows": [{"employee_id": str(books.employee), "employee_name": "Anna Andersson", **share}]}

  monkeypatch.setattr(posting_port, "post_journal_entry", spy)
  monkeypatch.setattr(vacation_liability, "generate_booked_vacation_spec", booked_spec)
  monkeypatch.setattr(vacation_liability_reconcile, "today_iso_stockholm", lambda: TODAY)
  return on


def lock(monkeypatch: pytest.MonkeyPatch, **verdict: Any) -> None:
  async def check(session: AsyncSession, company_id: UUID, day: str) -> dict[str, Any]:
    return verdict

  monkeypatch.setattr(public_v1, "check_period_lock", check)


class TestReconcileVacationLiability:
  async def test_previews_the_difference_as_one_verifikat_and_writes_nothing(self, on: Reconciling) -> None:
    outcome = await on.reconcile(dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    preview = outcome.preview
    assert (preview["as_of"], preview["would_post"], preview["description"]) == (AS_OF, True, f"Semesterlöneskuld per {AS_OF}")
    assert (preview["difference_2920"], preview["difference_2940"]) == (4000, 1256.8)
    assert len(preview["lines"]) == 4
    assert await on.wrote_nothing()

  async def test_posts_dated_the_as_of_date_and_stores_the_calculation_as_the_underlag(self, on: Reconciling) -> None:
    outcome = await on.reconcile()
    assert outcome.ok, outcome
    data = outcome.data
    assert (data["adjusted"], data["difference_2920"]) == (True, 4000)
    [request] = on.posted
    entry = await row(on.session, "journal_entries", data["journal_entry_id"])
    assert (data["voucher_series"], data["voucher_number"]) == (entry["voucher_series"], entry["voucher_number"])
    assert (entry["status"], entry["fiscal_period_id"], entry["entry_date"]) == ("posted", on.books.period, date.fromisoformat(AS_OF))
    assert (entry["source_type"], entry["description"]) == ("salary_payment", f"Semesterlöneskuld per {AS_OF}")
    assert ("2920", 4000) in [(line["account_number"], line["credit_amount"]) for line in request["input"]["lines"]]
    # The event is the adjustment kind, dated the as-of date.
    assert (request["event"]["kind"], request["event"]["occurredOn"]) == ("payroll.vacation_liability_adjusted", AS_OF)
    [stored] = await on.remeasurements()
    assert (stored["as_of_date"], stored["kind"], stored["journal_entry_id"]) == (date.fromisoformat(AS_OF), "standalone", entry["id"])
    assert stored["id"] == entry["source_id"]
    assert (stored["report"]["difference_2920"], "lines" in stored["report"]) == (4000, False)

  async def test_refuses_a_locked_period_before_anything_posts(self, on: Reconciling, monkeypatch: pytest.MonkeyPatch) -> None:
    lock(monkeypatch, locked=True, reason="period_locked_at_set", fiscal_period_id="fp-2025")
    outcome = await on.reconcile("2025-12-31")
    assert (outcome.ok, outcome.code) == (False, "PERIOD_LOCKED")
    assert outcome.details == {"reason": "period_locked_at_set", "fiscal_period_id": "fp-2025", "entry_date": "2025-12-31"}
    assert await on.wrote_nothing()

  async def test_hands_the_engines_own_refusal_to_the_door(self, on: Reconciling, monkeypatch: pytest.MonkeyPatch) -> None:
    # A lock set between the check and the posting: the company lock date covers the day.
    lock(monkeypatch, locked=False)
    sql = "UPDATE company_settings SET bookkeeping_locked_through = :d WHERE company_id = :c"
    await on.session.execute(text(sql), {"d": date.fromisoformat(AS_OF), "c": on.company})
    outcome = await on.reconcile()
    assert (outcome.ok, outcome.code) == (False, "VACATION_LIABILITY_RECONCILE_FAILED")
    assert f"Bokföringen är låst t.o.m. {AS_OF}" in str(outcome.error)
    assert await on.wrote_nothing()

  async def test_refuses_a_date_still_ahead(self, on: Reconciling) -> None:
    outcome = await on.reconcile("2026-10-31", dry_run=True)
    assert (outcome.ok, outcome.code) == (False, "VACATION_LIABILITY_DATE_AHEAD")
    assert on.books.valued == []

  async def test_refuses_a_date_no_fiscal_year_covers(self, on: Reconciling, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vacation_liability_remeasure, "booked_vacation_balances", booked_vacation_balances)
    outcome = await on.reconcile("2024-06-30", dry_run=True)
    assert (outcome.ok, outcome.code, outcome.details) == (False, "VACATION_LIABILITY_NO_FISCAL_PERIOD", {"as_of": "2024-06-30"})

  async def test_books_nothing_when_the_books_already_hold_the_liability(self, on: Reconciling, monkeypatch: pytest.MonkeyPatch) -> None:
    on.books.computed = (10000, 3142)
    # Nothing to book asks for no open period either.
    lock(monkeypatch, locked=True, reason="period_locked")
    outcome = await on.reconcile()
    assert (outcome.ok, outcome.data["adjusted"], outcome.data["journal_entry_id"]) == (True, False, None)
    assert await on.wrote_nothing()


class TestSetVacationLiabilityMethod:
  async def test_to_remeasure_previews_the_catch_up_as_of_today(self, on: Reconciling) -> None:
    outcome = await set_vacation_liability_method(on.ctx, "remeasure", dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    assert (outcome.preview["method"], outcome.preview["previous_method"]) == ("remeasure", "accrual")
    assert (outcome.preview["catch_up"]["as_of"], outcome.preview["catch_up"]["would_post"]) == (TODAY, True)
    assert await on.method() == "accrual"
    assert await on.wrote_nothing()

  async def test_to_remeasure_books_the_first_catch_up_then_switches(self, on: Reconciling) -> None:
    outcome = await set_vacation_liability_method(on.ctx, "remeasure", dry_run=False)
    assert (outcome.ok, outcome.data["method"], outcome.data["catch_up"]["adjusted"]) == (True, "remeasure", True)
    [stored] = await on.remeasurements()
    assert (stored["kind"], str(stored["journal_entry_id"])) == ("method_switch", outcome.data["catch_up"]["journal_entry_id"])
    assert await on.method() == "remeasure"

  async def test_to_remeasure_in_a_locked_period_is_refused_and_the_method_stays(self, on: Reconciling, monkeypatch: pytest.MonkeyPatch) -> None:
    lock(monkeypatch, locked=True, reason="company_lock_date_covers")
    outcome = await set_vacation_liability_method(on.ctx, "remeasure", dry_run=False)
    assert (outcome.ok, outcome.code) == (False, "PERIOD_LOCKED")
    assert await on.method() == "accrual"

  async def test_back_to_accrual_changes_only_the_setting(self, on: Reconciling) -> None:
    sql = "UPDATE company_settings SET salary_vacation_liability_method = 'remeasure' WHERE company_id = :c"
    await on.session.execute(text(sql), {"c": on.company})
    outcome = await set_vacation_liability_method(on.ctx, "accrual", dry_run=False)
    assert (outcome.ok, outcome.data) == (True, {"method": "accrual", "previous_method": "remeasure", "catch_up": None})
    assert await on.method() == "accrual"
    assert await on.wrote_nothing()


class TestPlanVacationLiabilityRemeasure:
  async def test_a_resumed_run_booking_computes_the_same_lines(self, on: Reconciling) -> None:
    run_id = await insert_run(on.session, on.company, on.books.user.id, period_month=10, payment_date=AS_OF)
    first = await plan_vacation_liability_remeasure(on.session, on.company, AS_OF, in_flight_run_id=str(run_id))

    # The first attempt posted the vacation verifikat, then stopped: 2920 and 2940 now include it.
    voucher = [("7290", 4000, 0), ("2920", 0, 4000), ("7519", 1256.8, 0), ("2940", 0, 1256.8)]
    await salary_entry(on.session, on.company, on.books.user.id, run_id, voucher, entry_date=AS_OF, voucher_number=7)
    assert (await on.books.ledger(on.session, on.company, AS_OF))["data"] == {"booked2920": 14000, "booked2940": 4398.8}
    resumed = await plan_vacation_liability_remeasure(on.session, on.company, AS_OF, in_flight_run_id=str(run_id))

    assert len(first["data"]["lines"]) == 4
    assert resumed["data"]["lines"] == first["data"]["lines"]
    assert resumed["data"]["booked_2920"] == 10000
