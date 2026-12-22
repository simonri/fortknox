"""Port of src/app/api/bookkeeping/currency-revaluation/monthly/__tests__/route.test.ts (6): the month-end
valutaomvärdering. The service is replaced as in the TS; the financial year is read from Postgres."""

from uuid import UUID

import httpx
import pytest
from api.bookkeeping import k3_endpoints
from api.currency.revaluation import ClosingRateUnavailableError
from api.currency.revaluation_monthly import MonthlyRevaluationError
from api.models.user import User
from api.settings import settings
from api.tests.bookkeeping.conftest import anonymous, answers, error_code, insert_period
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/bookkeeping/currency-revaluation/monthly"
MONTH_END = {"month_end": "2026-06-30"}
EXECUTE = "execute_monthly_currency_revaluation"


@pytest.fixture(autouse=True)
def switched_on(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "FX_MONTHLY_REVALUATION_ENABLED", "true")


async def year(session: AsyncSession, company: UUID, user: User) -> UUID:
  return await insert_period(session, company, user.id, "2026-01-01", "2026-12-31")


async def test_returns_401_when_not_authenticated(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
  executed = answers(monkeypatch, k3_endpoints, EXECUTE)
  assert (await anonymous(app, "POST", URL, json=MONTH_END)).status_code == 401
  assert executed == []


async def test_is_closed_while_the_flag_is_off(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "FX_MONTHLY_REVALUATION_ENABLED", "")
  res = await client.post(URL, json=MONTH_END)
  assert res.status_code == 503
  assert error_code(res) == "FX_MONTHLY_REVALUATION_DISABLED"


async def test_returns_400_for_a_missing_or_malformed_month_end(client: httpx.AsyncClient, company: UUID) -> None:
  assert (await client.post(URL, json={})).status_code == 400
  assert (await client.post(URL, json={"month_end": "30/6"})).status_code == 400


async def test_returns_404_when_no_financial_year_covers_the_month_end(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.post(URL, json=MONTH_END)
  assert res.status_code == 404
  assert error_code(res) == "FX_MONTHLY_REVALUATION_NO_PERIOD"


async def test_posts_the_revaluation_and_answers_both_verifikat(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  period = await year(session, company, user)
  result = {"entry": {"id": "reval-1", "voucher_series": "A", "voucher_number": 41}, "reversal": {"id": "storno-1"}, "preview": {"netEffect": 500}}
  executed = answers(monkeypatch, k3_endpoints, EXECUTE, result, None)
  res = await client.post(URL, json=MONTH_END)
  assert res.status_code == 200
  assert res.json()["data"] == {
    "journal_entry_id": "reval-1",
    "voucher_series": "A",
    "voucher_number": 41,
    "reversal_entry_id": "storno-1",
    "net_effect": 500,
  }
  assert executed == [(company, period, "2026-06-30", user.id)]
  assert (await client.post(URL, json=MONTH_END)).json() == {"data": None}


async def test_maps_the_service_refusals_to_their_codes(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
  await year(session, company, user)
  missing = {"currency": "EUR", "date": "2026-06-30"}
  answers(monkeypatch, k3_endpoints, EXECUTE, MonthlyRevaluationError("FX_MONTHLY_REVALUATION_EXISTS", "finns redan"), ClosingRateUnavailableError([missing]))
  res = await client.post(URL, json=MONTH_END)
  assert res.status_code == 409
  assert error_code(res) == "FX_MONTHLY_REVALUATION_EXISTS"
  no_rate = await client.post(URL, json=MONTH_END)
  assert error_code(no_rate) == "FX_CLOSING_RATE_UNAVAILABLE"
  assert no_rate.json()["error"]["details"] == {"missingRates": [missing]}
