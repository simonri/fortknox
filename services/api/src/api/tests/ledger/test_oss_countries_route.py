"""Port of src/app/api/bookkeeping/accounts/__tests__/oss-countries.test.ts (5 cases): POST
/bookkeeping/accounts/oss-countries, the HTTP contract of the dashboard door. The rules are vat's
lib/vat/oss-account-countries.ts (api.vat.service.set_oss_account_countries).

needs_stub: setOssAccountCountries is a PortStub until vat ports it, so the cases that reach it (404 for an account
outside the chart, 400 for a country the account cannot take, the success shape) wait for it. The 401 and 400 cases
run now; the TS's "no Supabase call" is the operation never being called.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.ledger.conftest import anonymous, insert_account
from api.vat import service as vat_service
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/bookkeeping/accounts/oss-countries"
NEEDS_RULES = pytest.mark.needs_stub("api.vat.service.set_oss_account_countries")


@pytest.fixture
def operation_calls(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  """Records a call to the operation while it is still the stub, then raises as the stub does."""
  calls: list[Any] = []
  real = vat_service.set_oss_account_countries

  async def spy(ctx: Any, items: Any, **kwargs: Any) -> Any:
    calls.append(items)
    return await real(ctx, items, **kwargs)

  monkeypatch.setattr(vat_service, "set_oss_account_countries", spy)
  return calls


async def sales_account(session: AsyncSession, company: UUID, user: User) -> None:
  await insert_account(session, company, user.id, "3149", account_name="Försäljning OSS Tyskland 19 %", default_vat_treatment="oss")


class TestPostOssCountries:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, operation_calls: list[Any]) -> None:
    response = await anonymous(app, "POST", URL, json={"accounts": [{"account_number": "3149", "country": "DE", "vat_rate": 19}]})
    assert response.status_code == 401
    assert operation_calls == []

  async def test_returns_400_for_a_body_without_accounts_and_for_an_account_without_a_country_field(
    self, client: httpx.AsyncClient, company: UUID, operation_calls: list[Any]
  ) -> None:
    for body in [{}, {"accounts": []}, {"accounts": [{"account_number": "3149"}]}, {"accounts": [{"country": "DE"}]}]:
      response = await client.post(URL, json=body)
      assert response.status_code == 400, body
    assert operation_calls == []

  @NEEDS_RULES
  async def test_returns_404_for_an_account_outside_the_chart(self, client: httpx.AsyncClient, company: UUID) -> None:
    response = await client.post(URL, json={"accounts": [{"account_number": "3999", "country": "DE", "vat_rate": 19}]})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "ACCOUNT_NOT_FOUND"

  @NEEDS_RULES
  async def test_returns_400_with_the_reason_in_swedish_for_a_country_the_account_cannot_take(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await sales_account(session, company, user)
    response = await client.post(URL, json={"accounts": [{"account_number": "3149", "country": "NO", "vat_rate": 25}]})
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert "inte ett annat EU-land" in error["message"]

  @NEEDS_RULES
  async def test_sets_the_country_and_the_rate_and_answers_the_accounts_as_they_stand(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await sales_account(session, company, user)

    response = await client.post(URL, json={"accounts": [{"account_number": "3149", "country": "DE", "vat_rate": 19}]})

    assert response.status_code == 200
    assert response.json()["data"] == {
      "accounts": [{"account_number": "3149", "account_name": "Försäljning OSS Tyskland 19 %", "kind": "sales", "oss_country": "DE", "oss_vat_rate": 19}],
      "updated": 1,
      "unchanged": 0,
    }
    row = (
      await session.execute(text("SELECT oss_country, oss_vat_rate FROM chart_of_accounts WHERE company_id = :c AND account_number = '3149'"), {"c": company})
    ).one()
    assert (row.oss_country, row.oss_vat_rate) == ("DE", Decimal(19))
