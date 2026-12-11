"""Ports of:

- src/app/api/bookkeeping/accounts/__tests__/prune.test.ts (11: usage and prune)
- src/app/api/currency/rate/__tests__/route.test.ts (9)

The account routes run against the migrated database (the TS's queued chart page and usage RPC are rows). The
currency route's collaborators were mocked in the TS (readCachedRate, fetchExchangeRate, guardSandbox) and are
replaced the same way here; the TS's "service client sentinel" (the cache must be read and warmed by the one client
that may write it) has no Fortknox counterpart, every server path may write the cache, so those cases assert the
arguments the route passes instead.
"""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.accounts import endpoints as account_endpoints
from api.common.dates import today_iso_stockholm
from api.currency import endpoints as currency_endpoints
from api.currency import riksbanken
from api.models.user import User
from api.onboarding import service as onboarding
from api.tests.ledger.conftest import account_row, anonymous, insert_account, insert_entry, insert_period
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def seed_chart(session: AsyncSession, company: UUID, user: User) -> None:
  """One system account, one used BAS account, one unused BAS account from the seed, one unused imported custom
  account; 1930 used 12 times and 3001 4 times."""
  await insert_account(session, company, user.id, "1930", account_name="Företagskonto", is_system_account=True)
  await insert_account(session, company, user.id, "3001", account_name="Försäljning")
  await insert_account(session, company, user.id, "5410", account_name="Förbrukningsinventarier")
  await insert_account(session, company, user.id, "19301", account_name="Sparkonto (import)", plan_type="full_bas")
  period = await insert_period(session, company, user.id)
  for _ in range(4):
    await insert_entry(session, company, user.id, period, [("1930", 100, 0), ("3001", 0, 100)])
  for _ in range(8):
    await insert_entry(session, company, user.id, period, [("1930", 100, 0), ("2010", 0, 100)])


async def insert_budget_lines(session: AsyncSession, company: UUID, user: User, account_number: str, months: int) -> None:
  period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c LIMIT 1"), {"c": company})).scalar_one()
  budget_id = (
    await session.execute(
      text("INSERT INTO budgets (company_id, user_id, fiscal_period_id, name) VALUES (:c, :u, :p, 'Budget 2026') RETURNING id"),
      {"c": company, "u": user.id, "p": period},
    )
  ).scalar_one()
  for month in range(1, months + 1):
    await session.execute(
      text("INSERT INTO budget_lines (budget_id, company_id, account_number, month, amount) VALUES (:b, :c, :a, :m, 100)"),
      {"b": budget_id, "c": company, "a": account_number, "m": date(2026, month, 1)},
    )


class TestAccountUsage:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/bookkeeping/accounts/usage")).status_code == 401

  async def test_returns_per_account_usage_counts_company_scoped(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await seed_chart(session, company, user)
    other = await make_company(session, user, name="Other AB", active=False)
    other_period = await insert_period(session, other, user.id)
    await insert_entry(session, other, user.id, other_period, [("5410", 1, 0), ("1930", 0, 1)])

    res = await client.get("/bookkeeping/accounts/usage")
    assert res.status_code == 200
    counts = {row["account_number"]: row["usage_count"] for row in res.json()["data"]}
    assert counts == {"1930": 12, "3001": 4, "2010": 8}

  async def test_returns_500_when_the_usage_read_fails(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(*args: Any) -> list[Any]:
      raise DBAPIError("SELECT", {}, Exception("boom"))

    monkeypatch.setattr(account_endpoints, "get_account_usage_counts", boom)
    assert (await client.get("/bookkeeping/accounts/usage")).status_code == 500


class TestPruneAccounts:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/bookkeeping/accounts/prune", json={"dry_run": True})).status_code == 401

  async def test_returns_400_when_dry_run_is_false_and_account_numbers_is_missing(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/bookkeeping/accounts/prune", json={"dry_run": False})).status_code == 400

  async def test_dry_run_returns_unused_non_system_accounts_as_deletable_the_rest_as_used(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await seed_chart(session, company, user)
    res = await client.post("/bookkeeping/accounts/prune", json={"dry_run": True})
    assert res.status_code == 200
    data = res.json()["data"]
    # Unused and non-system: the seeded 5410 and the imported 19301.
    assert sorted(a["account_number"] for a in data["deletable"]) == ["19301", "5410"]
    # The BAS-vs-custom marker drives the dialog's default selection.
    by_number = {a["account_number"]: a for a in data["deletable"]}
    assert by_number["5410"]["in_bas_reference"] is True
    assert by_number["19301"]["in_bas_reference"] is False
    # Used and system accounts land in the informational remainder.
    used = {a["account_number"]: a for a in data["used"]}
    assert {"1930", "3001"} <= set(used)
    assert used["3001"]["usage_count"] == 4

  async def test_execute_deletes_only_re_verified_unused_accounts_and_skips_the_rest(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await seed_chart(session, company, user)
    # The same deletable number under another company stays.
    other = await make_company(session, user, name="Other AB", active=False)
    await insert_account(session, other, user.id, "5410")

    # A used account (3001), a system account (1930), an unknown number (9999) and two deletable ones.
    res = await client.post("/bookkeeping/accounts/prune", json={"dry_run": False, "account_numbers": ["3001", "1930", "9999", "5410", "19301"]})
    assert res.status_code == 200
    data = res.json()["data"]
    assert sorted(data["deleted"]) == ["19301", "5410"]
    assert sorted(data["skipped"]) == ["1930", "3001"]
    assert data["not_found"] == ["9999"]
    assert await account_row(session, company, "5410") is None
    assert await account_row(session, company, "19301") is None
    assert await account_row(session, company, "1930") is not None
    assert await account_row(session, company, "3001") is not None
    assert await account_row(session, other, "5410") is not None

  async def test_execute_with_nothing_deletable_deletes_nothing_and_reports_the_skips(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await seed_chart(session, company, user)
    res = await client.post("/bookkeeping/accounts/prune", json={"dry_run": False, "account_numbers": ["3001"]})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["deleted"] == []
    assert data["skipped"] == ["3001"]
    assert await account_row(session, company, "3001") is not None

  async def test_keeps_an_account_a_budget_uses_not_deletable_listed_as_used_with_its_budget_lines(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await seed_chart(session, company, user)
    await insert_budget_lines(session, company, user, "5410", 12)

    preview = await client.post("/bookkeeping/accounts/prune", json={"dry_run": True})
    assert preview.status_code == 200
    data = preview.json()["data"]
    assert [a["account_number"] for a in data["deletable"]] == ["19301"]
    used = {a["account_number"]: a for a in data["used"]}
    assert used["5410"]["usage_count"] == 0
    assert used["5410"]["budget_line_count"] == 12

    res = await client.post("/bookkeeping/accounts/prune", json={"dry_run": False, "account_numbers": ["5410", "19301"]})
    assert res.status_code == 200
    assert res.json()["data"]["deleted"] == ["19301"]
    assert res.json()["data"]["skipped"] == ["5410"]
    assert await account_row(session, company, "5410") is not None

  async def test_returns_500_when_the_budget_usage_read_fails_deleting_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await seed_chart(session, company, user)

    async def boom(*args: Any) -> list[Any]:
      raise DBAPIError("SELECT", {}, Exception("boom"))

    monkeypatch.setattr(account_endpoints, "get_account_budget_line_counts", boom)
    res = await client.post("/bookkeeping/accounts/prune", json={"dry_run": False, "account_numbers": ["5410"]})
    assert res.status_code == 500
    assert await account_row(session, company, "5410") is not None

  async def test_returns_403_when_the_member_lacks_write_permission(self, client: httpx.AsyncClient, session: AsyncSession, user: User) -> None:
    await make_company(session, user, role="viewer")
    assert (await client.post("/bookkeeping/accounts/prune", json={"dry_run": True})).status_code == 403


class CurrencyFakes:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.blocked: JSONResponse | None = None
    self.cached: dict[str, Any] | None = None
    self.fetched: dict[str, Any] | None = None
    self.guard_calls: list[tuple[Any, UUID]] = []
    self.cache_calls: list[tuple[str, str]] = []
    self.fetch_calls: list[tuple[str, str | None, Any]] = []

    async def guard(session: AsyncSession, company_id: UUID) -> JSONResponse | None:
      self.guard_calls.append((session, company_id))
      return self.blocked

    async def read_cached(session: AsyncSession, currency: str, day: str) -> dict[str, Any] | None:
      self.cache_calls.append((currency, day))
      return self.cached

    async def fetch(currency: str, day: str | None = None, session: AsyncSession | None = None) -> dict[str, Any] | None:
      self.fetch_calls.append((currency, day, session))
      return self.fetched

    monkeypatch.setattr(onboarding, "guard_sandbox", guard)
    monkeypatch.setattr(riksbanken, "read_cached_rate", read_cached)
    monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch)


@pytest.fixture
def fx(monkeypatch: pytest.MonkeyPatch) -> CurrencyFakes:
  return CurrencyFakes(monkeypatch)


class TestCurrencyRate:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "GET", "/currency/rate", params={"currency": "EUR"})
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_400_for_an_invalid_currency(self, client: httpx.AsyncClient, company: UUID, fx: CurrencyFakes) -> None:
    res = await client.get("/currency/rate", params={"currency": "JPY"})
    assert res.status_code == 400
    assert res.json()["error"] == "Invalid currency"
    assert fx.fetch_calls == []

  async def test_returns_400_for_a_malformed_date(self, client: httpx.AsyncClient, company: UUID, fx: CurrencyFakes) -> None:
    res = await client.get("/currency/rate", params={"currency": "EUR", "date": "2025-1-5"})
    assert res.status_code == 400
    assert res.json()["error"] == "Invalid date (expected YYYY-MM-DD)"
    assert fx.fetch_calls == []

  async def test_returns_400_for_a_shape_valid_but_impossible_date(self, client: httpx.AsyncClient, company: UUID, fx: CurrencyFakes) -> None:
    # Passes the YYYY-MM-DD regex but parses to an Invalid Date.
    res = await client.get("/currency/rate", params={"currency": "EUR", "date": "2025-13-45"})
    assert res.status_code == 400
    assert res.json()["error"] == "Invalid date (expected YYYY-MM-DD)"
    assert fx.fetch_calls == []

  async def test_returns_403_for_sandbox_companies_without_any_riksbanken_traffic(self, client: httpx.AsyncClient, company: UUID, fx: CurrencyFakes) -> None:
    fx.blocked = JSONResponse({"error": "Inte tillgängligt i sandlådan."}, status_code=403)
    # Even with a cache miss the external fetch must never fire.
    res = await client.get("/currency/rate", params={"currency": "EUR", "date": "2025-01-15"})
    assert res.status_code == 403
    assert [c[1] for c in fx.guard_calls] == [company]
    assert fx.fetch_calls == []

  async def test_serves_a_cache_hit_without_calling_fetch_exchange_rate(self, client: httpx.AsyncClient, company: UUID, fx: CurrencyFakes) -> None:
    fx.cached = {"currency": "EUR", "rate": 11.11, "date": "2025-01-15"}
    res = await client.get("/currency/rate", params={"currency": "EUR", "date": "2025-01-15"})
    assert res.status_code == 200
    assert res.json() == {"data": {"currency": "EUR", "rate": 11.11, "date": "2025-01-15"}}
    assert fx.cache_calls == [("EUR", "2025-01-15")]
    assert fx.fetch_calls == []

  async def test_falls_through_to_fetch_exchange_rate_with_the_session_on_cache_miss(self, client: httpx.AsyncClient, company: UUID, fx: CurrencyFakes) -> None:
    fx.fetched = {"currency": "EUR", "rate": 11.42, "date": "2025-01-15"}
    res = await client.get("/currency/rate", params={"currency": "EUR", "date": "2025-01-15"})
    assert res.status_code == 200
    assert res.json() == {"data": {"currency": "EUR", "rate": 11.42, "date": "2025-01-15"}}
    assert fx.cache_calls == [("EUR", "2025-01-15")]
    assert [(c[0], c[1]) for c in fx.fetch_calls] == [("EUR", "2025-01-15")]
    # The cache is warmed through the same session that read it.
    assert fx.fetch_calls[0][2] is fx.guard_calls[0][0]

  async def test_reads_the_swedish_day_when_no_date_is_given_also_on_new_years_night(
    self, client: httpx.AsyncClient, company: UUID, fx: CurrencyFakes, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    fx.cached = {"currency": "EUR", "rate": 11.42, "date": "2027-01-01"}
    monkeypatch.setattr(currency_endpoints, "today_iso_stockholm", lambda: today_iso_stockholm(datetime(2026, 12, 31, 23, 30, tzinfo=UTC)))
    await client.get("/currency/rate", params={"currency": "EUR"})
    assert fx.cache_calls == [("EUR", "2027-01-01")]

  async def test_returns_502_when_both_the_cache_and_riksbanken_come_up_empty(self, client: httpx.AsyncClient, company: UUID, fx: CurrencyFakes) -> None:
    res = await client.get("/currency/rate", params={"currency": "EUR", "date": "2025-01-15"})
    assert res.status_code == 502
    assert res.json()["error"] == "Could not fetch exchange rate"
