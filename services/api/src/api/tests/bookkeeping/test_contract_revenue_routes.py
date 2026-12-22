"""Ports of the pågående arbeten route tests of bookkeeping.api.13:

- src/app/api/bookkeeping/contract-revenue/__tests__/route.test.ts (14)
- src/app/api/bookkeeping/contract-revenue/contracts/__tests__/route.test.ts (7)
- src/app/api/bookkeeping/contract-revenue/year/__tests__/route.test.ts (10)

The register is the closing module's and stubbed here; the TS mocked the same functions."""

from collections.abc import AsyncIterator, Callable
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.bookkeeping.service import BookkeepingDatabaseError
from api.closing import contract_revenue as register
from api.closing.contract_revenue import ContractRevenueError
from api.models.user import User
from api.settings import settings
from api.tests.bookkeeping.conftest import anonymous, answers, error_code
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

BASE = "/bookkeeping/contract-revenue"
CONTRACTS = f"{BASE}/contracts"
YEAR = f"{BASE}/year"
PERIOD = "5b0f8a8e-8d2a-4d4f-9a55-0f0b8b8f6a11"
SETTINGS = {"method": "successiv", "revenue_account": "3090"}
CONTRACT = {
  "name": "Ombyggnad",
  "kind": "fast_pris",
  "figures_as_of": "2026-12-31",
  "contract_value": 1_000_000,
  "expected_total_cost": 800_000,
  "costs_to_date": 400_000,
  "billed_to_date": 450_000,
}


@pytest.fixture(autouse=True)
def switched_on(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "CONTRACT_REVENUE_ENABLED", "true")


class TestGet:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", BASE)).status_code == 401

  async def test_is_closed_while_the_flag_is_off(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CONTRACT_REVENUE_ENABLED", "")
    res = await client.get(BASE)
    assert res.status_code == 503
    assert error_code(res) == "CONTRACT_REVENUE_DISABLED"

  async def test_answers_the_settings_and_the_uppdrag(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, register, "get_contract_revenue_settings", SETTINGS)
    listed = answers(monkeypatch, register, "list_contracts", [{"id": "c1", "name": "Ombyggnad"}])
    res = await client.get(BASE)
    assert res.status_code == 200
    assert res.json()["data"] == {"settings": SETTINGS, "contracts": [{"id": "c1", "name": "Ombyggnad"}]}
    assert listed == [(company,)]


class TestPutSettings:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = answers(monkeypatch, register, "save_contract_revenue_settings")
    assert (await anonymous(app, "PUT", BASE, json=SETTINGS)).status_code == 401
    assert saved == []

  @pytest.mark.parametrize(
    "body",
    [
      {"method": "other", "revenue_account": "3090"},
      {"method": "successiv", "revenue_account": 3090},
      {"method": "successiv", "revenue_account": "3910"},
    ],
  )
  async def test_returns_400_for_an_unknown_method_a_numeric_account_or_one_outside_nettoomsattning(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, body: dict[str, Any]
  ) -> None:
    saved = answers(monkeypatch, register, "save_contract_revenue_settings")
    assert (await client.put(BASE, json=body)).status_code == 400
    assert saved == []

  async def test_refuses_an_account_a_momsruta_reads(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, register, "save_contract_revenue_settings", ContractRevenueError("CONTRACT_REVENUE_ACCOUNT_VAT", {"account": "3001"}))
    res = await client.put(BASE, json={"method": "successiv", "revenue_account": "3001"})
    assert res.status_code == 409
    assert error_code(res) == "CONTRACT_REVENUE_ACCOUNT_VAT"
    assert res.json()["error"]["details"] == {"account": "3001"}

  async def test_refuses_an_account_with_posted_lines_for_something_else(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    answers(monkeypatch, register, "save_contract_revenue_settings", ContractRevenueError("CONTRACT_REVENUE_ACCOUNT_IN_USE", {"account": "3090"}))
    res = await client.put(BASE, json=SETTINGS)
    assert res.status_code == 409
    assert error_code(res) == "CONTRACT_REVENUE_ACCOUNT_IN_USE"

  async def test_returns_404_for_an_account_missing_from_the_chart(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, register, "save_contract_revenue_settings", ContractRevenueError("CONTRACT_REVENUE_ACCOUNT_MISSING"))
    assert (await client.put(BASE, json=SETTINGS)).status_code == 404

  async def test_saves_the_method_and_the_account(self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    body = {"method": "fardigstallande", "revenue_account": "3090"}
    saved = answers(monkeypatch, register, "save_contract_revenue_settings", body)
    res = await client.put(BASE, json=body)
    assert res.status_code == 200
    assert res.json() == {"data": body}
    assert saved == [(company, user.id, body)]


class TestDeleteSettings:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    deleted = answers(monkeypatch, register, "delete_contract_revenue_settings")
    assert (await anonymous(app, "DELETE", BASE)).status_code == 401
    assert deleted == []

  async def test_is_closed_while_the_flag_is_off(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CONTRACT_REVENUE_ENABLED", "")
    deleted = answers(monkeypatch, register, "delete_contract_revenue_settings")
    assert (await client.delete(BASE)).status_code == 503
    assert deleted == []

  async def test_refuses_a_reader(self, client: httpx.AsyncClient, viewer_company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    deleted = answers(monkeypatch, register, "delete_contract_revenue_settings")
    assert (await client.delete(BASE)).status_code == 403
    assert deleted == []

  async def test_returns_409_when_nothing_is_chosen(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, register, "delete_contract_revenue_settings", ContractRevenueError("CONTRACT_REVENUE_NOT_CONFIGURED"))
    res = await client.delete(BASE)
    assert res.status_code == 409
    assert error_code(res) == "CONTRACT_REVENUE_NOT_CONFIGURED"

  async def test_removes_the_method_and_the_account(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    deleted = answers(monkeypatch, register, "delete_contract_revenue_settings")
    res = await client.delete(BASE)
    assert res.status_code == 200
    assert res.json() == {"data": None}
    assert deleted == [(company,)]


class TestPostContract:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", CONTRACTS, json=CONTRACT)).status_code == 401

  @pytest.mark.parametrize("change", [{"costs_to_date": -1}, {"grade_method": "fysisk"}])
  async def test_returns_400_for_a_negative_amount_or_a_stated_grade_method_without_the_grade(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, change: dict[str, Any]
  ) -> None:
    created = answers(monkeypatch, register, "create_contract")
    assert (await client.post(CONTRACTS, json={**CONTRACT, **change})).status_code == 400
    assert created == []

  async def test_adds_the_uppdrag_with_the_defaults_filled_in(
    self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    created = answers(monkeypatch, register, "create_contract", {"id": "c1"})
    res = await client.post(CONTRACTS, json=CONTRACT)
    assert res.status_code == 201
    [(company_id, user_id, input_)] = created
    assert (company_id, user_id) == (company, user.id)
    assert (input_["retained_amounts"], input_["reliable_outcome"], input_["grade_method"], input_["stated_grade"]) == (0, True, "utgifter", None)


class TestPutAndDeleteContract:
  async def test_is_closed_while_the_flag_is_off(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CONTRACT_REVENUE_ENABLED", "")
    assert (await client.put(f"{CONTRACTS}/c1", json=CONTRACT)).status_code == 503
    assert (await client.delete(f"{CONTRACTS}/c1")).status_code == 503

  async def test_returns_400_for_an_incomplete_body(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.put(f"{CONTRACTS}/c1", json={"name": "x"})).status_code == 400

  async def test_returns_404_for_an_uppdrag_outside_the_company(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, register, "update_contract", ContractRevenueError("CONTRACT_REVENUE_NOT_FOUND"))
    answers(monkeypatch, register, "delete_contract", ContractRevenueError("CONTRACT_REVENUE_NOT_FOUND"))
    assert (await client.put(f"{CONTRACTS}/other", json=CONTRACT)).status_code == 404
    assert (await client.delete(f"{CONTRACTS}/other")).status_code == 404

  async def test_states_the_figures_anew_and_removes_an_uppdrag(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    updated = answers(monkeypatch, register, "update_contract", {"id": "c1"})
    deleted = answers(monkeypatch, register, "delete_contract")
    assert (await client.put(f"{CONTRACTS}/c1", json=CONTRACT)).status_code == 200
    [(company_id, contract_id, input_)] = updated
    assert (company_id, contract_id, input_["name"]) == (company, "c1", "Ombyggnad")
    res = await client.delete(f"{CONTRACTS}/c1")
    assert res.status_code == 200
    assert res.json()["data"] == {"id": "c1"}
    assert deleted == [(company, "c1")]


class TestGetYear:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"{YEAR}?fiscal_period_id={PERIOD}")).status_code == 401

  async def test_returns_400_without_a_financial_year(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    previewed = answers(monkeypatch, register, "preview_contract_revenue_year")
    assert (await client.get(YEAR)).status_code == 400
    assert previewed == []

  async def test_returns_404_for_a_financial_year_outside_the_company(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    answers(monkeypatch, register, "preview_contract_revenue_year", ContractRevenueError("CONTRACT_REVENUE_NO_PERIOD"))
    assert (await client.get(YEAR, params={"fiscal_period_id": PERIOD})).status_code == 404

  async def test_answers_what_booking_the_year_would_do(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    previewed = answers(monkeypatch, register, "preview_contract_revenue_year", {"balansdag": "2026-12-31", "lines": []})
    res = await client.get(YEAR, params={"fiscal_period_id": PERIOD})
    assert res.status_code == 200
    assert res.json()["data"]["balansdag"] == "2026-12-31"
    assert previewed == [(company, PERIOD)]


class TestPostYear:
  async def test_is_closed_while_the_flag_is_off(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "CONTRACT_REVENUE_ENABLED", "")
    assert (await client.post(YEAR, json={"fiscal_period_id": PERIOD})).status_code == 503

  async def test_returns_400_for_a_malformed_financial_year(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(YEAR, json={"fiscal_period_id": "x"})).status_code == 400

  async def test_refuses_a_year_not_reported_under_k3_and_a_booking_computed_from_a_changed_register(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    codes = ["CONTRACT_REVENUE_NOT_K3", "CONTRACT_REVENUE_STALE", "CONTRACT_REVENUE_LATER_YEAR_BOOKED"]
    answers(monkeypatch, register, "book_contract_revenue_year", ContractRevenueError(codes[0], {"framework": "k2"}), *map(ContractRevenueError, codes[1:]))
    responses = [await client.post(YEAR, json={"fiscal_period_id": PERIOD}) for _ in codes]
    assert [error_code(r) for r in responses] == codes
    assert [r.status_code for r in responses[:2]] == [409, 409]

  async def test_refuses_figures_stated_for_another_day_and_open_issues(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    details = {"balansdag": "2026-12-31", "contracts": ["Ombyggnad"]}
    answers(
      monkeypatch,
      register,
      "book_contract_revenue_year",
      ContractRevenueError("CONTRACT_REVENUE_FIGURES_DATE", details),
      ContractRevenueError("CONTRACT_REVENUE_INCOMPLETE"),
    )
    res = await client.post(YEAR, json={"fiscal_period_id": PERIOD})
    assert res.status_code == 409
    assert error_code(res) == "CONTRACT_REVENUE_FIGURES_DATE"
    assert res.json()["error"]["details"] == details
    assert (await client.post(YEAR, json={"fiscal_period_id": PERIOD})).status_code == 409

  async def test_answers_a_booking_refused_behind_a_lock_as_400_period_locked(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    refusal = BookkeepingDatabaseError("commit_contract_revenue", "Cannot post contract revenue in a locked or closed fiscal period", "23514")
    answers(monkeypatch, register, "book_contract_revenue_year", refusal)
    res = await client.post(YEAR, json={"fiscal_period_id": PERIOD})
    assert res.status_code == 400
    assert error_code(res) == "PERIOD_LOCKED"

  async def test_books_the_year_and_answers_the_verifikat_or_null_when_nothing_changed(
    self, client: httpx.AsyncClient, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    entry = {"id": "je-1", "voucher_series": "A", "voucher_number": 88}
    booked = answers(monkeypatch, register, "book_contract_revenue_year", {"entry": entry}, {"entry": None})
    res = await client.post(YEAR, json={"fiscal_period_id": PERIOD})
    assert res.status_code == 200
    assert res.json()["data"] == {"journal_entry_id": "je-1", "voucher_series": "A", "voucher_number": 88}
    assert booked == [(company, user.id, PERIOD)]
    assert (await client.post(YEAR, json={"fiscal_period_id": PERIOD})).json() == {"data": None}
