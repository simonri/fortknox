"""Ports of the read-side account route tests:

- src/app/api/bookkeeping/account-balances/__tests__/route.test.ts (4)
- src/app/api/bookkeeping/accounts/bas-catalog/__tests__/route.test.ts (3)
- src/app/api/bookkeeping/accounts/__tests__/reference.test.ts (7: reference and bas-lookup)

The routes run against the migrated database. getOpeningBalances is reports' (a stub until reports lands); the TS
mocked it, and so does this file. Assertions on the Supabase call chain (the stable account_number order, the
company_id filter) become assertions on the rows answered: another company's chart never answers.
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.reports import service as reports
from api.tests.ledger.conftest import anonymous, insert_account, insert_entry, insert_period
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def opening_balances(monkeypatch: pytest.MonkeyPatch, balances: dict[str, dict[str, Decimal]], ob_entry_id: UUID | None) -> list[dict[str, Any]]:
  calls: list[dict[str, Any]] = []

  async def fake(session: AsyncSession, company_id: UUID, period: dict[str, Any] | None, *, dimensions: Any = None) -> dict[str, Any]:
    calls.append({"company_id": company_id, "period": period})
    return {"balances": balances, "obEntryId": str(ob_entry_id) if ob_entry_id is not None else None}

  monkeypatch.setattr(reports, "get_opening_balances", fake)
  return calls


class TestAccountBalances:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "GET", "/bookkeeping/account-balances", params={"accounts": "1930", "as_of": "2026-06-30"})
    assert res.status_code == 401

  async def test_returns_400_for_an_invalid_account_number(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get("/bookkeeping/account-balances", params={"accounts": "not-an-account", "as_of": "2026-06-30"})
    assert res.status_code == 400

  async def test_returns_zero_balances_when_no_fiscal_period_contains_the_date(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get("/bookkeeping/account-balances", params={"accounts": "1930", "as_of": "2026-06-30"})
    assert res.status_code == 200
    assert res.json()["data"] == [{"account_number": "1930", "balance": 0}]

  async def test_combines_opening_balances_with_aggregated_period_activity(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_account(session, company, user.id, "1930")
    period = await insert_period(session, company, user.id)
    # The opening-balance entry: its lines are in the opening balances, so the period activity leaves it out.
    opening, _ = await insert_entry(session, company, user.id, period, [("1930", 1000, 0), ("2010", 0, 1000)], entry_date=date(2026, 1, 1))
    await insert_entry(session, company, user.id, period, [("1930", 250, 0), ("3001", 0, 250)], entry_date=date(2026, 3, 1))
    await insert_entry(session, company, user.id, period, [("6110", 50, 0), ("1930", 0, 50)], entry_date=date(2026, 6, 30))
    # After as_of: not counted.
    await insert_entry(session, company, user.id, period, [("1930", 999, 0), ("3001", 0, 999)], entry_date=date(2026, 7, 1))
    calls = opening_balances(monkeypatch, {"1930": {"debit": Decimal(1000), "credit": Decimal(0)}}, opening)

    res = await client.get("/bookkeeping/account-balances", params={"accounts": "1930", "as_of": "2026-06-30"})
    assert res.status_code == 200
    assert res.json()["data"] == [{"account_number": "1930", "balance": 1200}]
    assert calls == [{"company_id": company, "period": {"period_start": "2026-01-01", "opening_balance_entry_id": None}}]


class TestBasCatalog:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "GET", "/bookkeeping/accounts/bas-catalog")
    assert res.status_code == 401

  async def test_returns_the_full_bas_catalogue_with_the_projected_fields(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get("/bookkeeping/accounts/bas-catalog")
    body = res.json()
    assert res.status_code == 200
    assert isinstance(body["data"], list)
    # The real BAS 2026 chart is ~1,286 accounts.
    assert len(body["data"]) > 1000
    it = next(a for a in body["data"] if a["account_number"] == "6540")
    assert {k: it[k] for k in ("account_number", "account_name", "account_class", "account_group")} == {
      "account_number": "6540",
      "account_name": "IT-tjänster",
      "account_class": 6,
      "account_group": "65",
    }
    assert isinstance(it["description"], str)

  async def test_sets_a_client_cache_header(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get("/bookkeeping/accounts/bas-catalog")
    assert "max-age=" in res.headers["Cache-Control"]


class TestAccountsReference:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "GET", "/bookkeeping/accounts/reference")
    assert res.status_code == 401

  async def test_pages_the_chart_with_a_stable_account_number_order_and_returns_activation_status(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "3001")
    await insert_account(session, company, user.id, "1930")
    await insert_account(session, company, user.id, "2440", is_active=False, is_system_account=True)
    other = await make_company(session, user, name="Other AB", active=False)
    await insert_account(session, other, user.id, "5010")

    res = await client.get("/bookkeeping/accounts/reference")
    assert res.status_code == 200
    data = res.json()["data"]
    # Only the company's activation rows, in account_number order; the BAS catalogue is merged client-side.
    assert [a["account_number"] for a in data] == ["1930", "2440", "3001"]
    row = next(a for a in data if a["account_number"] == "1930")
    assert row == {"account_number": "1930", "is_active": True, "is_system_account": False}
    assert next(a for a in data if a["account_number"] == "2440") == {"account_number": "2440", "is_active": False, "is_system_account": True}


class TestBasLookup:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "GET", "/bookkeeping/accounts/bas-lookup", params={"numbers": "1930"})
    assert res.status_code == 401

  async def test_resolves_known_bas_numbers_and_flags_unknown_ones(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get("/bookkeeping/accounts/bas-lookup", params={"numbers": "1930,0000"})
    assert res.status_code == 200
    data = res.json()["data"]
    bas = next(a for a in data if a["account_number"] == "1930")
    assert bas["known"] is True
    # Known from the static catalogue, not held by the company: activating it inserts a new row.
    assert bas["in_chart"] is False
    unknown = next(a for a in data if a["account_number"] == "0000")
    assert unknown == {"account_number": "0000", "account_name": None, "known": False, "in_chart": False, "is_active": False}

  async def test_reports_a_deactivated_custom_account_as_known_and_in_the_chart(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "3910", account_name="Hyresintäkter egen", is_active=False)
    # Defense in depth: another company's chart must not answer.
    other = await make_company(session, user, name="Other AB", active=False)
    await insert_account(session, other, user.id, "3911", account_name="Annans konto")

    res = await client.get("/bookkeeping/accounts/bas-lookup", params={"numbers": "3910,3911"})
    assert res.status_code == 200
    row, foreign = res.json()["data"]
    # 3910 is not in the BAS catalogue: without the chart read this was known:false.
    assert row["known"] is True
    assert row["in_chart"] is True
    assert row["is_active"] is False
    assert row["account_name"] == "Hyresintäkter egen"
    assert foreign["in_chart"] is False
    assert foreign["account_name"] != "Annans konto"

  async def test_prefers_the_companys_own_account_name_over_the_bas_catalog_name(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "1930", account_name="Företagskonto SEB")
    res = await client.get("/bookkeeping/accounts/bas-lookup", params={"numbers": "1930"})
    data = res.json()["data"]
    assert data[0]["account_name"] == "Företagskonto SEB"
    assert data[0]["in_chart"] is True

  async def test_rejects_an_oversized_numbers_list_with_400(self, client: httpx.AsyncClient, company: UUID) -> None:
    many = ",".join(str(10000 + i) for i in range(2001))
    res = await client.get("/bookkeeping/accounts/bas-lookup", params={"numbers": many})
    assert res.status_code == 400
