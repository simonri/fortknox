"""Port of src/app/api/cash-accounts/__tests__/create-card-route.test.ts (9 cases, 18 rows): POST /cash-accounts with kind
'card' (a company card, api.cash_accounts.manage.create_card_account). The insert payloads are the stored rows, the usage
counts are real verifikat, and the lost race is a card inserted on the ledger while the chart row is written."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.cash_accounts import invoice_payee
from api.models.user import User
from api.tests.banking.conftest import insert_cash_account, set_role
from api.tests.ledger.conftest import anonymous, insert_entry, insert_period
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

CARD = {"kind": "card", "name": "Eurocard Företag", "currency": "SEK", "card_issuer": "eurocard"}


async def cards(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  found = await session.execute(text("SELECT * FROM cash_accounts WHERE company_id = :c AND kind = 'card' ORDER BY ledger_account"), {"c": company})
  return [dict(r) for r in found.mappings()]


class TestCreateCard:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", "/cash-accounts", json=CARD)).status_code == 401

  @pytest.mark.parametrize(
    "body",
    [
      {**CARD, "ledger_account": "1930"},
      {**CARD, "ledger_account": "2893"},
      {**CARD, "ledger_account": "2440"},
      {**CARD, "ledger_account": 2890},
      {**CARD, "card_last4": ["366"]},
      {**CARD, "card_last4": ["36a7"]},
      {"kind": "card", "name": "Kort", "currency": "SEK"},
      {**CARD, "payee": {"bankgiro": "5050-1234"}},
      {**CARD, "invoice_payee": True},
      {**CARD, "card_issuer": "visa_gold"},
    ],
    ids=[
      "a bank ledger",
      "2893 (skulder till närstående)",
      "the supplier payable",
      "a number instead of a string",
      "three digits as last four",
      "letters as last four",
      "no issuer",
      "payee details",
      "printed as payee",
      "an unknown issuer",
    ],
  )
  async def test_returns_400_and_writes_nothing(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, body: dict[str, Any]) -> None:
    assert (await client.post("/cash-accounts", json=body)).status_code == 400
    assert await cards(session, company) == []

  async def test_returns_400_for_card_fields_on_a_bank_account(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/cash-accounts", json={"name": "Sparkonto", "currency": "SEK", "card_issuer": "amex"})).status_code == 400

  async def test_returns_403_for_a_member_and_writes_nothing(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await set_role(session, company, user.id, "member")
    assert (await client.post("/cash-accounts", json=CARD)).status_code == 403
    assert await cards(session, company) == []

  async def test_returns_409_when_another_account_holds_the_ledger(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, ledger_account="1930")
    await insert_cash_account(session, company, ledger_account="2890", kind="card", card_issuer="amex")
    res = await client.post("/cash-accounts", json={**CARD, "ledger_account": "2890"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CASH_ACCOUNT_LEDGER_TAKEN"
    assert len(await cards(session, company)) == 1

  async def test_creates_the_card_on_the_ledger_asked_for_with_the_chart_row(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await insert_cash_account(session, company, ledger_account="1930")
    res = await client.post("/cash-accounts", json={**CARD, "ledger_account": "2899", "card_last4": ["3667", "3667", "1234"], "voucher_series": "K"})
    assert res.status_code == 201
    assert res.json()["data"]["ledger_account"] == "2899"
    [card] = await cards(session, company)
    expected = {
      "company_id": company,
      "ledger_account": "2899",
      "currency": "SEK",
      "name": "Eurocard Företag",
      "kind": "card",
      "card_issuer": "eurocard",
      "card_last4": ["3667", "1234"],
      "voucher_series": "K",
      "enabled": True,
      "is_primary": False,
      "invoice_payee": False,
      "source": "manual",
    }
    assert {k: card[k] for k in expected} == expected
    # The chart row the ledger needs, named by BAS.
    chart = (
      await session.execute(text("SELECT account_name FROM chart_of_accounts WHERE company_id = :c AND account_number = '2899'"), {"c": company})
    ).scalar_one()
    assert chart != "Eurocard Företag"

  async def test_suggests_2890_when_no_verifikat_uses_it(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_cash_account(session, company, ledger_account="1930")
    period = await insert_period(session, company, user.id)
    await insert_entry(session, company, user.id, period, [("6540", 100, 0), ("1930", 0, 100)])
    res = await client.post("/cash-accounts", json=CARD)
    assert res.status_code == 201
    [card] = await cards(session, company)
    assert (card["ledger_account"], card["kind"]) == ("2890", "card")

  async def test_suggests_2899_when_2890_already_carries_other_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_cash_account(session, company, ledger_account="1930")
    period = await insert_period(session, company, user.id)
    await insert_entry(session, company, user.id, period, [("6540", 100, 0), ("2890", 0, 100)])
    res = await client.post("/cash-accounts", json=CARD)
    assert res.status_code == 201
    assert [c["ledger_account"] for c in await cards(session, company)] == ["2899"]

  async def test_answers_409_when_the_insert_loses_a_race_for_the_ledger(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    real = invoice_payee.ensure_chart_account

    async def lose_the_race(s: AsyncSession, *args: Any) -> None:
      await real(s, *args)
      await insert_cash_account(s, company, ledger_account="2890", kind="card", card_issuer="amex")

    monkeypatch.setattr(invoice_payee, "ensure_chart_account", lose_the_race)
    res = await client.post("/cash-accounts", json={**CARD, "ledger_account": "2890"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CASH_ACCOUNT_LEDGER_TAKEN"
