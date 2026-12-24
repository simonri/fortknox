"""Port of src/app/api/salary/vacation-liability/__tests__/routes.test.ts (12 cases): the dashboard doors of the
semesterlöneskuld, their pinned previews and refusals. TestBooksOnRealRows runs the service through the doors (its own
suites, vacation-liability-reconcile and -remeasure.test.ts, come with later chunks); the valuation has its own suite too,
so here it is a fixed one."""

from datetime import date
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.agent.preview_token import canonical_json, compute_preview_token
from api.bookkeeping.fiscal_year_service import OperationOutcome
from api.common.dates import today_iso_stockholm
from api.models.user import User
from api.public_v1 import service as public_v1
from api.salary import vacation_liability_reconcile, vacation_liability_remeasure
from api.tests.ledger.conftest import insert_account, insert_entry, insert_period
from api.tests.salary.conftest import anonymous, as_viewer, count, insert_employee, insert_run, refuse, row, salary_entry
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

RECONCILE = "/salary/vacation-liability/reconcile"
METHOD = "/salary/vacation-liability/method"
PREVIEW = {
  "as_of": "2026-10-25",
  "would_post": True,
  "difference_2920": 4000,
  "lines": [{"account_number": "2920", "debit_amount": 0, "credit_amount": 4000}],
}


class TestPreviewToken:
  """The fingerprint of lib/operations/preview-token.ts, pinned against tokens the TS computed."""

  def test_the_canonical_json_and_the_token_are_the_ts_s(self) -> None:
    preview = {
      "as_of": "2026-10-25",
      "would_post": True,
      "difference_2920": 4000.0,
      "computed_avgifter": 1256.8,
      "note": "Semesterlöneskuld",
      "lines": [{"account_number": "2920", "debit_amount": 0, "credit_amount": 4000, "line_description": None}],
    }
    assert canonical_json(preview) == (
      '{"as_of":"2026-10-25","computed_avgifter":1256.8,"difference_2920":4000,"lines":[{"account_number":"2920","credit_amount":4000,'
      + '"debit_amount":0,"line_description":null}],"note":"Semesterlöneskuld","would_post":true}'
    )
    token = compute_preview_token(
      operation_id="salary.vacation-liability.reconcile",
      company_id="AAAAAAAA-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
      input_={"as_of": "2026-10-25"},
      preview=preview,
    )
    assert token == "pv1.UaiPOo0lUmC-GAL5syT265tMuimkuwZhKLbwcTUuZN0"

  def test_leaves_the_volatile_keys_out(self) -> None:
    token = compute_preview_token(
      operation_id="suppliers.archive",
      company_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
      input_={},
      preview={"a": 1, "archived_at": "x"},
      volatile_keys=("archived_at",),
    )
    assert token == "pv1.fSo_FSMku9zzE57ijfMEs5cdFbGfW73RsszeoublGaY"


@pytest.fixture
def reconcile(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  state: dict[str, Any] = {"calls": [], "preview": PREVIEW, "refusal": None}

  async def fake(ctx: Any, as_of: str, *, dry_run: bool) -> OperationOutcome:
    state["calls"].append((as_of, dry_run))
    if state["refusal"]:
      return state["refusal"]
    if dry_run:
      return OperationOutcome(ok=True, dry_run=True, preview=state["preview"])
    return OperationOutcome(ok=True, data={"adjusted": True, "journal_entry_id": "je-41"})

  monkeypatch.setattr(vacation_liability_reconcile, "reconcile_vacation_liability", fake)
  return state


@pytest.mark.asyncio
class TestReconcile:
  BODY = {"as_of": "2026-10-25", "dry_run": True}

  async def test_401_when_not_signed_in(self, app: FastAPI, reconcile: dict[str, Any]) -> None:
    assert (await anonymous(app, "POST", RECONCILE, json=self.BODY)).status_code == 401
    assert reconcile["calls"] == []

  async def test_403_for_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, reconcile: dict[str, Any]) -> None:
    await as_viewer(session, company, user)
    assert (await client.post(RECONCILE, json=self.BODY)).status_code == 403
    assert reconcile["calls"] == []

  async def test_400_on_a_malformed_date_or_an_unknown_field(self, client: httpx.AsyncClient, company: UUID, reconcile: dict[str, Any]) -> None:
    assert (await client.post(RECONCILE, json={"as_of": "2026-13-45"})).status_code == 400
    assert (await client.post(RECONCILE, json={"as_of": "2026-10-25", "lines": []})).status_code == 400
    assert reconcile["calls"] == []

  async def test_the_dry_run_answers_the_preview_and_its_token(self, client: httpx.AsyncClient, company: UUID, reconcile: dict[str, Any]) -> None:
    response = await client.post(RECONCILE, json=self.BODY)
    assert response.status_code == 200
    assert response.json()["data"]["preview"] == PREVIEW
    assert response.json()["data"]["preview_token"].startswith("pv1.")

  async def test_books_with_the_token_of_the_preview_the_dialog_showed(self, client: httpx.AsyncClient, company: UUID, reconcile: dict[str, Any]) -> None:
    token = (await client.post(RECONCILE, json=self.BODY)).json()["data"]["preview_token"]
    response = await client.post(RECONCILE, json={"as_of": "2026-10-25", "preview_token": token})
    assert (response.status_code, response.json()) == (200, {"data": {"adjusted": True, "journal_entry_id": "je-41"}})
    assert reconcile["calls"][-1] == ("2026-10-25", False)

  async def test_409_preview_stale_when_the_books_moved_since_the_preview_with_the_fresh_one(
    self, client: httpx.AsyncClient, company: UUID, reconcile: dict[str, Any]
  ) -> None:
    token = (await client.post(RECONCILE, json=self.BODY)).json()["data"]["preview_token"]
    reconcile["preview"] = {**PREVIEW, "difference_2920": 4100}
    response = await client.post(RECONCILE, json={"as_of": "2026-10-25", "preview_token": token})
    error = response.json()["error"]
    assert (response.status_code, error["code"], error["details"]["preview"]["difference_2920"]) == (409, "PREVIEW_STALE", 4100)
    assert error["details"]["preview_token"] not in ("", token)
    assert ("2026-10-25", False) not in reconcile["calls"]

  async def test_a_locked_period_answers_the_engines_refusal_in_swedish(self, client: httpx.AsyncClient, company: UUID, reconcile: dict[str, Any]) -> None:
    reconcile["refusal"] = OperationOutcome(ok=False, code="PERIOD_LOCKED", details={"entry_date": "2025-12-31"})
    response = await client.post(RECONCILE, json={"as_of": "2025-12-31", "dry_run": True})
    error = response.json()["error"]
    assert (response.status_code, error["code"], error["message"]) == (400, "PERIOD_LOCKED", "Bokföringen är låst för denna period.")


@pytest.mark.asyncio
class TestMethod:
  async def test_get_answers_the_current_method(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.get(METHOD)
    assert (response.status_code, response.json()) == (200, {"data": {"method": "accrual"}})

  async def test_post_401_when_not_signed_in(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", METHOD, json={"method": "remeasure", "dry_run": True})).status_code == 401

  async def test_post_403_for_a_member_who_is_not_owner_or_admin(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, reconcile: dict[str, Any]
  ) -> None:
    await session.execute(text("UPDATE company_members SET role = 'member' WHERE company_id = :c AND user_id = :u"), {"c": company, "u": user.id})
    assert (await client.post(METHOD, json={"method": "remeasure", "dry_run": True})).status_code == 403
    assert reconcile["calls"] == []

  async def test_post_400_on_an_unknown_method(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(METHOD, json={"method": "true_up"})).status_code == 400

  async def test_previews_the_catch_up_then_switches_with_the_pinned_preview(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    preview = {"method": "remeasure", "previous_method": "accrual", "catch_up": PREVIEW}

    async def fake(ctx: Any, method: str, *, dry_run: bool) -> OperationOutcome:
      if dry_run:
        return OperationOutcome(ok=True, dry_run=True, preview=preview)
      return OperationOutcome(ok=True, data={**preview, "catch_up": {"journal_entry_id": "je-41"}})

    monkeypatch.setattr(vacation_liability_reconcile, "set_vacation_liability_method", fake)
    dry = (await client.post(METHOD, json={"method": "remeasure", "dry_run": True})).json()["data"]
    assert dry["preview"] == preview
    response = await client.post(METHOD, json={"method": "remeasure", "preview_token": dry["preview_token"]})
    assert (response.status_code, response.json()["data"]["method"]) == (200, "remeasure")


class Books:
  """Anna owes 14 000 + 4 398.80 computed; the ledger holds 10 000 on 2920 and 3 142 on 2940."""

  def __init__(self, session: AsyncSession, company: UUID, user: User) -> None:
    self.session, self.company, self.user = session, company, user
    self.computed = (14000.0, 4398.8)
    self.today = today_iso_stockholm()

  async def seed(self) -> None:
    session, company, user = self.session, self.company, self.user
    year = date.fromisoformat(self.today).year
    self.employee = await insert_employee(session, company, user.id)
    self.period = await insert_period(session, company, user.id, start=date(year, 1, 1), end=date(year, 12, 31))
    for number in ("1930", "7290", "2920", "7519", "2940"):
      await insert_account(session, company, user.id, number)
    accrued = [("7290", 10000, 0), ("2920", 0, 10000), ("7519", 3142, 0), ("2940", 0, 3142)]
    await insert_entry(session, company, user.id, self.period, accrued, entry_date=date(year, 1, 1))

  async def valuation(self, session: AsyncSession, company_id: Any, as_of: str, *, in_flight_run_id: str | None = None) -> dict[str, Any]:
    liability, avgifter = self.computed
    return {
      "as_of_date": as_of,
      "basis": "calendar",
      "vacation_year_start": "2026-01-01",
      "day_value_policy": "daily_divisor",
      "settlement_year": 2026,
      "rows": [
        {
          "employee_id": str(self.employee),
          "employee_name": "Anna Andersson",
          "vacation_rule": "sammaloneregeln",
          "liability_change_account": "7290",
          "default_dimensions": None,
          "days": {"current_year_days": 10, "saved_days": 0, "earning_days": 0, "unclosed_year_days": 0, "total_days": 10},
          "day_value_sek": liability / 10,
          "valued_days": 10,
          "earning_sek": 0,
          "day_value_basis": "current_pay",
          "variable_vacation_pay_sek": 0,
          "computed_liability_sek": liability,
          "avgifter_rate": 0.3142,
          "computed_avgifter_sek": avgifter,
        }
      ],
      "totals": {"computed_liability": liability, "computed_avgifter": avgifter},
    }

  async def ledger(self, session: AsyncSession, company_id: Any, as_of: str) -> dict[str, Any]:
    """booked_vacation_balances over the posted lines (its trial balance is reports')."""
    sql = (
      "SELECT coalesce(sum(l.credit_amount - l.debit_amount), 0) FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id "
      + "WHERE e.company_id = :c AND e.status = 'posted' AND l.account_number = :a AND e.entry_date <= CAST(:d AS date)"
    )
    held = {a: float((await session.execute(text(sql), {"c": company_id, "a": a, "d": date.fromisoformat(as_of)})).scalar_one()) for a in ("2920", "2940")}
    return {"ok": True, "data": {"booked2920": held["2920"], "booked2940": held["2940"]}}


@pytest_asyncio.fixture
async def books(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> Books:
  books = Books(session, company, user)
  await books.seed()
  monkeypatch.setattr(vacation_liability_remeasure, "compute_vacation_liability", books.valuation)
  monkeypatch.setattr(vacation_liability_remeasure, "booked_vacation_balances", books.ledger)
  return books


@pytest.mark.asyncio
class TestBooksOnRealRows:
  async def lines(self, session: AsyncSession, entry_id: str) -> list[tuple[Any, ...]]:
    sql = "SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order"
    return [tuple(r) for r in await session.execute(text(sql), {"e": entry_id})]

  async def remeasurements(self, session: AsyncSession, company: UUID) -> int:
    return await count(session, "SELECT count(*) FROM vacation_liability_remeasurements WHERE company_id = :c", c=company)

  async def test_the_preview_the_voucher_and_the_stored_calculation_agree(self, client: httpx.AsyncClient, session: AsyncSession, books: Books) -> None:
    dry = (await client.post(RECONCILE, json={"as_of": books.today, "dry_run": True})).json()["data"]
    preview = dry["preview"]
    assert (preview["would_post"], preview["difference_2920"], preview["difference_2940"]) == (True, 4000, 1256.8)
    assert preview["description"] == f"Semesterlöneskuld per {books.today}"
    [employee] = preview["employees"]
    assert (employee["employee_name"], employee["liability_days"], employee["adjustment_2920"]) == ("Anna Andersson", 10, 4000)
    assert await self.remeasurements(session, books.company) == 0

    response = await client.post(RECONCILE, json={"as_of": books.today, "preview_token": dry["preview_token"]})
    assert response.status_code == 200, response.text
    assert "warnings" not in response.json()
    data = response.json()["data"]
    assert (data["adjusted"], data["computed_liability"], data["booked_2920"]) == (True, 14000, 10000)
    posted = [(a, float(d), float(c)) for a, d, c in await self.lines(session, data["journal_entry_id"])]
    assert posted == [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in preview["lines"]]
    assert posted == [("7290", 4000, 0), ("2920", 0, 4000), ("7519", 1256.8, 0), ("2940", 0, 1256.8)]
    entry = await row(session, "journal_entries", data["journal_entry_id"])
    stored = await row(session, "vacation_liability_remeasurements", entry["source_id"])
    assert (entry["status"], entry["source_type"], entry["voucher_number"]) == ("posted", "salary_payment", data["voucher_number"])
    assert (stored["kind"], stored["salary_run_id"], stored["journal_entry_id"]) == ("standalone", None, entry["id"])

    # A repeat is harmless: every difference is within 1 krona.
    again = (await client.post(RECONCILE, json={"as_of": books.today})).json()["data"]
    assert (again["adjusted"], again["journal_entry_id"]) == (False, None)

  async def test_refuses_a_date_ahead_a_date_without_a_fiscal_year_and_a_locked_period(
    self, client: httpx.AsyncClient, session: AsyncSession, books: Books, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    ahead = (await client.post(RECONCILE, json={"as_of": "2099-01-01"})).json()["error"]
    assert (ahead["code"], ahead["details"]) == ("VACATION_LIABILITY_DATE_AHEAD", {"as_of": "2099-01-01", "today": books.today})

    async def locked(session: AsyncSession, company_id: Any, day: str) -> dict[str, Any]:
      return {"locked": True, "reason": "period_locked", "fiscal_period_id": str(books.period)}

    monkeypatch.setattr(public_v1, "check_period_lock", locked)
    refused = (await client.post(RECONCILE, json={"as_of": books.today, "dry_run": True})).json()["error"]
    assert (refused["code"], refused["details"]["reason"], refused["details"]["entry_date"]) == ("PERIOD_LOCKED", "period_locked", books.today)

    async def uncovered(*_: Any) -> dict[str, Any]:
      return {"ok": False, "code": "VALIDATION_ERROR", "details": {"message": "Ingen räkenskapsperiod täcker"}}

    monkeypatch.setattr(vacation_liability_remeasure, "booked_vacation_balances", uncovered)
    assert (await client.post(RECONCILE, json={"as_of": books.today})).json()["error"]["code"] == "VACATION_LIABILITY_NO_FISCAL_PERIOD"
    assert await self.remeasurements(session, books.company) == 0

  async def test_a_calculation_that_cannot_be_stored_is_a_warning_on_the_posted_voucher(
    self, client: httpx.AsyncClient, session: AsyncSession, books: Books
  ) -> None:
    await refuse(session, "vacation_liability_remeasurements", "BEFORE INSERT")
    response = await client.post(RECONCILE, json={"as_of": books.today})
    assert (response.status_code, response.json()["data"]["adjusted"]) == (200, True)
    assert [w["code"] for w in response.json()["warnings"]] == ["VACATION_LIABILITY_REPORT_NOT_STORED"]

  async def test_the_switch_books_the_catch_up_and_changes_the_method(self, client: httpx.AsyncClient, session: AsyncSession, books: Books) -> None:
    dry = (await client.post(METHOD, json={"method": "remeasure", "dry_run": True})).json()["data"]
    assert (dry["preview"]["previous_method"], dry["preview"]["catch_up"]["difference_2920"]) == ("accrual", 4000)
    assert (await client.get(METHOD)).json()["data"]["method"] == "accrual"
    response = await client.post(METHOD, json={"method": "remeasure", "preview_token": dry["preview_token"]})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["catch_up"]["adjusted"] is True
    assert (await client.get(METHOD)).json()["data"]["method"] == "remeasure"
    kinds = await session.execute(text("SELECT kind FROM vacation_liability_remeasurements WHERE company_id = :c"), {"c": books.company})
    assert list(kinds.scalars()) == ["method_switch"]
    # Back to accrual: only the setting changes.
    back = (await client.post(METHOD, json={"method": "accrual"})).json()["data"]
    assert back == {"method": "accrual", "previous_method": "remeasure", "catch_up": None}

  async def test_a_resumed_runs_own_vouchers_are_not_its_starting_point(self, session: AsyncSession, books: Books) -> None:
    run_id = await insert_run(session, books.company, books.user.id)
    await salary_entry(session, books.company, books.user.id, run_id, [("7290", 4000, 0), ("2920", 0, 4000)], entry_date=books.today, voucher_number=7)
    own = await vacation_liability_remeasure.plan_vacation_liability_remeasure(session, books.company, books.today, in_flight_run_id=str(run_id))
    other = await vacation_liability_remeasure.plan_vacation_liability_remeasure(session, books.company, books.today)
    assert (own["data"]["booked_2920"], own["data"]["difference_2920"]) == (10000, 4000)
    assert (other["data"]["booked_2920"], other["data"]["difference_2920"]) == (14000, 0)
