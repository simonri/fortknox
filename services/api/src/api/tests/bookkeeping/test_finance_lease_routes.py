"""Ports of the finansiell leasing route tests of bookkeeping.api.13:

- src/app/api/bookkeeping/finance-leases/__tests__/route.test.ts (6)
- src/app/api/bookkeeping/finance-leases/book/__tests__/route.test.ts (6)
- src/app/api/bookkeeping/finance-leases/[id]/__tests__/route.test.ts (4)

The register is the closing module's and stubbed here; the TS mocked the same functions. Its list test ran the real
leaseSchedule, which is stubbed too, so the recognised amounts come from a replaced one."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.closing import finance_lease as register
from api.closing.finance_lease import FinanceLeaseError, LeaseSchedule
from api.models.user import User
from api.settings import settings
from api.tests.bookkeeping.conftest import anonymous, answers, error_code
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

BASE = "/bookkeeping/finance-leases"
BOOK = f"{BASE}/book"
PERIOD = "5b0f8a8e-8d2a-4d4f-9a55-0f0b8b8f6a11"
BODY = {
  "name": "Grävmaskin",
  "start_date": "2026-01-01",
  "fair_value": 100_000,
  "payment": 40_000,
  "number_of_payments": 3,
  "periods_per_year": 1,
  "payments_in_advance": False,
  "annual_rate_percent": 10,
  "useful_life_months": 60,
  "asset_account": "1227",
  "accumulated_depreciation_account": "1229",
  "liability_account": "2399",
  "lease_cost_account": "5220",
}
ROW = {**BODY, "id": "lease-1", "interest_account": "8419", "initial_entry_id": None}


@pytest.fixture(autouse=True)
def switched_on(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "FINANCE_LEASE_ENABLED", "true")


class TestList:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    listed = answers(monkeypatch, register, "list_finance_leases", [])
    assert (await anonymous(app, "GET", BASE)).status_code == 401
    assert listed == []

  async def test_is_closed_while_the_flag_is_off(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FINANCE_LEASE_ENABLED", "")
    res = await client.get(BASE)
    assert res.status_code == 503
    assert error_code(res) == "FINANCE_LEASE_DISABLED"

  async def test_lists_the_leases_with_their_recognised_amounts_and_the_opt_in(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    listed = answers(monkeypatch, register, "list_finance_leases", [ROW])
    answers(monkeypatch, register, "finance_lease_capitalisation_chosen", True)
    monkeypatch.setattr(register, "lease_from_row", lambda row: row["id"])
    monkeypatch.setattr(register, "lease_schedule", lambda lease: LeaseSchedule(99_474.08, 99_474.08, 36) if lease == "lease-1" else None)
    res = await client.get(BASE)
    assert res.status_code == 200
    assert res.json()["data"] == {
      "capitalisation_chosen": True,
      "leases": [{**ROW, "initial_asset": 99_474.08, "initial_liability": 99_474.08, "depreciation_months": 36}],
    }
    assert listed == [(company,)]


class TestCreate:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    created = answers(monkeypatch, register, "create_finance_lease", ROW)
    assert (await anonymous(app, "POST", BASE, json=BODY)).status_code == 401
    assert created == []

  @pytest.mark.parametrize("change", [{"start_date": "2026-01-15"}, {"asset_account": 1227}, {"direct_costs": 500}])
  async def test_returns_400_for_a_start_mid_month_a_numeric_account_or_a_direct_cost_without_its_account(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any]
  ) -> None:
    created = answers(monkeypatch, register, "create_finance_lease", ROW)
    assert (await client.post(BASE, json={**BODY, **change})).status_code == 400
    assert created == []

  async def test_registers_the_lease_with_the_default_interest_accrual_and_depreciation_accounts(
    self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    created = answers(monkeypatch, register, "create_finance_lease", ROW)
    res = await client.post(BASE, json=BODY)
    assert res.status_code == 201
    assert res.json()["data"]["id"] == "lease-1"
    [(company_id, user_id, input_)] = created
    assert (company_id, user_id) == (company, user.id)
    expected = {
      "interest_account": "8419",
      "accrued_interest_account": "2960",
      "depreciation_account": "7836",
      "direct_cost_account": None,
      "guaranteed_residual": 0,
    }
    assert {k: input_[k] for k in expected} == expected


class TestBook:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    booked = answers(monkeypatch, register, "book_finance_lease_year")
    assert (await anonymous(app, "POST", BOOK, json={"fiscal_period_id": PERIOD})).status_code == 401
    assert booked == []

  async def test_is_closed_while_the_flag_is_off(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FINANCE_LEASE_ENABLED", "")
    assert (await client.post(BOOK, json={"fiscal_period_id": PERIOD})).status_code == 503

  async def test_returns_400_without_a_financial_year(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(BOOK, json={})).status_code == 400
    assert (await client.post(BOOK, json={"fiscal_period_id": "not-a-uuid"})).status_code == 400

  async def test_returns_404_for_a_financial_year_outside_the_company(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, register, "book_finance_lease_year", FinanceLeaseError("FINANCE_LEASE_NO_PERIOD"))
    res = await client.post(BOOK, json={"fiscal_period_id": PERIOD})
    assert res.status_code == 404
    assert error_code(res) == "FINANCE_LEASE_NO_PERIOD"

  async def test_maps_a_year_already_booked_and_an_unbooked_earlier_start_to_409(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers(
      monkeypatch,
      register,
      "book_finance_lease_year",
      FinanceLeaseError("FINANCE_LEASE_YEAR_ALREADY_POSTED"),
      FinanceLeaseError("FINANCE_LEASE_START_NOT_BOOKED", {"leases": ["Grävmaskin"]}),
    )
    assert (await client.post(BOOK, json={"fiscal_period_id": PERIOD})).status_code == 409
    res = await client.post(BOOK, json={"fiscal_period_id": PERIOD})
    assert res.status_code == 409
    assert error_code(res) == "FINANCE_LEASE_START_NOT_BOOKED"
    assert res.json()["error"]["details"] == {"leases": ["Grävmaskin"]}

  async def test_books_the_year_and_answers_its_verifikat(
    self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    result = {
      "initial_entries": [{"id": "start-1", "voucher_series": "A", "voucher_number": 7}],
      "year_end_entry": {"id": "ye-1", "voucher_series": "A", "voucher_number": 90},
    }
    booked = answers(monkeypatch, register, "book_finance_lease_year", result)
    res = await client.post(BOOK, json={"fiscal_period_id": PERIOD})
    assert res.status_code == 200
    assert res.json()["data"] == {
      "initial_entries": [{"journal_entry_id": "start-1", "voucher_series": "A", "voucher_number": 7}],
      "year_end_entry": {"journal_entry_id": "ye-1", "voucher_series": "A", "voucher_number": 90},
    }
    assert booked == [(company, user.id, PERIOD)]


class TestGet:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"{BASE}/lease-1")).status_code == 401

  async def test_is_closed_while_the_flag_is_off(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "FINANCE_LEASE_ENABLED", "")
    read = answers(monkeypatch, register, "get_finance_lease")
    assert (await client.get(f"{BASE}/lease-1")).status_code == 503
    assert read == []

  async def test_returns_404_for_a_lease_outside_the_company(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    read = answers(monkeypatch, register, "get_finance_lease", FinanceLeaseError("FINANCE_LEASE_NOT_FOUND"))
    res = await client.get(f"{BASE}/other")
    assert res.status_code == 404
    assert error_code(res) == "FINANCE_LEASE_NOT_FOUND"
    assert read == [(company, "other")]

  async def test_answers_the_lease_and_its_schedule(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    shown = {"index": 0, "date": "2026-12-31", "payment": 400, "interest": 100, "amortisation": 300, "liability": 700}
    schedule = LeaseSchedule(1000, 1000, 36, [{**shown, "accrual_from_month": 0, "accrual_to_month": 12}])
    answers(monkeypatch, register, "get_finance_lease", ({"id": "lease-1", "name": "Grävmaskin"}, schedule))
    res = await client.get(f"{BASE}/lease-1")
    assert res.status_code == 200
    assert res.json()["data"] == {
      "lease": {"id": "lease-1", "name": "Grävmaskin"},
      "schedule": {"initial_asset": 1000, "initial_liability": 1000, "depreciation_months": 36, "rows": [shown]},
    }
