"""Ports of src/app/api/cash-accounts/__tests__/create-route.test.ts (4) and
src/app/api/cash-accounts/payee-defaults/__tests__/route.test.ts (8): POST /cash-accounts (manual bank account) and
GET/PUT /cash-accounts/payee-defaults; plus GET /cash-accounts with its bank_connection embed (stubs.csv: ledger.api.08).

The TS mocked findFreeLedgerAccount and asserted the insert/upsert payloads on the mock. Here the real allocator runs
(the company already holds 1930, so the next free slot is 1931, the TS's mocked answer) and the payloads are the
stored rows.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.cash_accounts import service as cash_service
from api.models.user import User
from api.tests.banking.conftest import insert_bank_connection, insert_cash_account, set_role
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CA_1 = UUID("11111111-1111-4111-8111-111111111111")


async def cash_rows(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM cash_accounts WHERE company_id = :c ORDER BY ledger_account"), {"c": company})
  return [dict(r) for r in rows.mappings()]


async def defaults(session: AsyncSession, company: UUID) -> list[tuple[str, UUID]]:
  rows = await session.execute(text("SELECT currency, cash_account_id FROM invoice_payee_defaults WHERE company_id = :c ORDER BY currency"), {"c": company})
  return [tuple(r) for r in rows]  # type: ignore[misc]


class TestCreate:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", "/cash-accounts", json={"name": "Sparkonto", "currency": "SEK"})).status_code == 401

  async def test_returns_400_on_an_invalid_body(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    assert (await client.post("/cash-accounts", json={"currency": "SEK"})).status_code == 400
    assert (await client.post("/cash-accounts", json={"name": "X", "currency": "SEK", "payee": {"bankgiro": "12"}})).status_code == 400
    assert (await client.post("/cash-accounts", json={"name": "X", "currency": "SEK", "ledger_account": "1510"})).status_code == 400
    assert (await client.post("/cash-accounts", json={"name": "X", "currency": "SEK", "ledger_account": "1910"})).status_code == 400
    assert await cash_rows(session, company) == []

  async def test_returns_403_for_a_member(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await set_role(session, company, user.id, "member")
    assert (await client.post("/cash-accounts", json={"name": "Sparkonto", "currency": "SEK"})).status_code == 403
    assert await cash_rows(session, company) == []

  async def test_creates_the_account_on_the_next_free_19xx_slot_with_the_payee_fields(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_cash_account(session, company, ledger_account="1930", is_primary=True)
    calls: list[tuple[Any, ...]] = []
    real = cash_service.find_free_ledger_account

    async def spy(s: AsyncSession, company_id: Any, currency: str, exclude: Any = (), **kw: Any) -> Any:
      calls.append((company_id, currency, set(exclude)))
      return await real(s, company_id, currency, exclude, **kw)

    monkeypatch.setattr(cash_service, "find_free_ledger_account", spy)
    res = await client.post("/cash-accounts", json={"name": "Sparkonto", "currency": "SEK", "payee": {"bankgiro": "5050-1234", "plusgiro": ""}})
    assert res.status_code == 201
    assert res.json()["data"]["ledger_account"] == "1931"
    assert calls == [(company, "SEK", {"1930"})]
    created = next(r for r in await cash_rows(session, company) if r["ledger_account"] == "1931")
    assert {k: created[k] for k in ("company_id", "ledger_account", "currency", "name", "source", "invoice_payee", "bankgiro", "plusgiro")} == {
      "company_id": company,
      "ledger_account": "1931",
      "currency": "SEK",
      "name": "Sparkonto",
      "source": "manual",
      "invoice_payee": True,
      "bankgiro": "5050-1234",
      "plusgiro": None,
    }
    # The number exists in the chart so bookings and pickers see it.
    chart = (
      await session.execute(text("SELECT account_name FROM chart_of_accounts WHERE company_id = :c AND account_number = '1931'"), {"c": company})
    ).scalar_one()
    assert chart


class TestPayeeDefaults:
  async def test_get_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", "/cash-accounts/payee-defaults")).status_code == 401

  async def test_get_lists_bank_type_accounts_and_the_defaults_dropping_psp_clearing_accounts(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    await insert_cash_account(session, company, id=CA_1, ledger_account="1930", bankgiro="5050-1055", invoice_payee=True)
    await insert_cash_account(session, company, ledger_account="1686")
    await session.execute(
      text("INSERT INTO invoice_payee_defaults (company_id, currency, cash_account_id) VALUES (:c, 'SEK', :ca)"), {"c": company, "ca": CA_1}
    )
    res = await client.get("/cash-accounts/payee-defaults")
    assert res.status_code == 200
    data = res.json()["data"]
    assert [a["id"] for a in data["accounts"]] == [str(CA_1)]
    assert [(d["currency"], d["cash_account_id"]) for d in data["defaults"]] == [("SEK", str(CA_1))]

  async def test_put_returns_400_on_an_unknown_currency_or_a_malformed_id(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    assert (await client.put("/cash-accounts/payee-defaults", json={"currency": "JPY", "cash_account_id": str(CA_1)})).status_code == 400
    assert (await client.put("/cash-accounts/payee-defaults", json={"currency": "SEK", "cash_account_id": "nope"})).status_code == 400
    assert await defaults(session, company) == []

  async def test_put_returns_403_for_a_member(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_cash_account(session, company, id=CA_1, bankgiro="5050-1055", invoice_payee=True)
    await set_role(session, company, user.id, "member")
    assert (await client.put("/cash-accounts/payee-defaults", json={"currency": "SEK", "cash_account_id": str(CA_1)})).status_code == 403
    assert await defaults(session, company) == []

  @pytest.mark.parametrize(
    ("columns", "currency", "reason"),
    [
      ({"ledger_account": "1930", "enabled": False, "invoice_payee": True, "bankgiro": "5050-1055"}, "SEK", "disabled"),
      ({"ledger_account": "1930", "enabled": True, "invoice_payee": False, "bankgiro": "5050-1055"}, "SEK", "not_payee"),
      # cash_accounts_payee_admin_only refuses payee fields on a PSP row, so the row the TS queued (1686 flagged as
      # payee with a bankgiro) cannot exist; a bare 1686 row is still refused first for not being a bank account.
      ({"ledger_account": "1686", "enabled": True}, "SEK", "not_bank_account"),
      ({"ledger_account": "1930", "enabled": True, "invoice_payee": True, "bankgiro": "5050-1055", "payee_iban": None}, "EUR", "unusable_for_currency"),
    ],
  )
  async def test_put_returns_400_when_the_account_is_disabled_not_a_payee_a_psp_row_or_unusable_for_the_currency(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, columns: dict[str, Any], currency: str, reason: str
  ) -> None:
    await insert_cash_account(session, company, id=CA_1, **columns)
    res = await client.put("/cash-accounts/payee-defaults", json={"currency": currency, "cash_account_id": str(CA_1)})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVOICE_PAYEE_ACCOUNT_INVALID"
    assert res.json()["error"]["details"]["reason"] == reason
    assert await defaults(session, company) == []

  async def test_put_returns_404_when_the_account_is_not_one_of_the_companys(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.put("/cash-accounts/payee-defaults", json={"currency": "SEK", "cash_account_id": str(CA_1)})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "CASH_ACCOUNT_NOT_FOUND"

  async def test_put_upserts_the_default_and_returns_the_refreshed_state(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, id=CA_1, ledger_account="1930", invoice_payee=True, bankgiro="5050-1055")
    res = await client.put("/cash-accounts/payee-defaults", json={"currency": "SEK", "cash_account_id": str(CA_1)})
    assert res.status_code == 200
    assert res.json()["data"]["defaults"][0]["cash_account_id"] == str(CA_1)
    assert await defaults(session, company) == [("SEK", CA_1)]

  async def test_put_with_null_clears_the_default_for_that_currency(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, id=CA_1, ledger_account="1930", invoice_payee=True, bankgiro="5050-1055", payee_iban="SE4550000000058398257466")
    await session.execute(
      text("INSERT INTO invoice_payee_defaults (company_id, currency, cash_account_id) VALUES (:c, 'SEK', :ca), (:c, 'EUR', :ca)"), {"c": company, "ca": CA_1}
    )
    res = await client.put("/cash-accounts/payee-defaults", json={"currency": "EUR", "cash_account_id": None})
    assert res.status_code == 200
    assert await defaults(session, company) == [("SEK", CA_1)]


class TestList:
  """GET /cash-accounts: listForCompany, with the bank_connection embed the web's reference-data hooks read."""

  async def test_lists_primary_first_then_by_ledger_with_each_rows_bank_connection(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    connection = await insert_bank_connection(session, company, user.id, bank_name="Handelsbanken", status="active")
    await insert_cash_account(session, company, ledger_account="1940", enabled=False)
    await insert_cash_account(session, company, ledger_account="1932", currency="EUR", bank_connection_id=connection, source="enable_banking")
    await insert_cash_account(session, company, ledger_account="1930", is_primary=True)
    res = await client.get("/cash-accounts")
    assert res.status_code == 200
    data = res.json()["data"]
    assert [(a["ledger_account"], a["bank_connection"]) for a in data] == [
      ("1930", None),
      ("1932", {"bank_name": "Handelsbanken", "status": "active"}),
      ("1940", None),
    ]
    enabled = (await client.get("/cash-accounts", params={"enabled_only": "true"})).json()["data"]
    assert [a["ledger_account"] for a in enabled] == ["1930", "1932"]
