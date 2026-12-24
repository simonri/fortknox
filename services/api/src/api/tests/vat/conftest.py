"""Shared fixtures for the VAT tests: a company in the migrated database with the settings, räkenskapsår and deadlines a test
names, where Accounted's tests queued a mocked Supabase client."""

from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.common.route_context import request_user
from api.invoices import service as invoices_service
from api.models.user import User
from api.onboarding import service as onboarding
from api.reports import vat_revenue_accounts
from api.tax import service as tax_service
from api.tests.fixtures.scratch import scratch_database
from api.tests.ledger.owner_fakes import guard_sandbox
from api.tests.parties.owner_fakes import fake_if_stubbed
from api.tests.tenancy.conftest import make_company
from api.tests.vat import twins
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class Filer:
  """A VAT-registered company: an e-filing aktiebolag on the calendar year without EU trade unless a test says otherwise."""

  session: AsyncSession
  company_id: UUID
  user_id: UUID

  async def years(self, *spans: tuple[str, str]) -> None:
    """Recorded räkenskapsår, written past the triggers: stored years a door refuses today, as an old import left them."""
    await self.session.execute(text("SET LOCAL session_replication_role = replica"))
    for start, end in spans:
      await self.session.execute(
        text("INSERT INTO fiscal_periods (user_id, company_id, name, period_start, period_end) VALUES (:u, :c, :n, :s, :e)"),
        {"u": self.user_id, "c": self.company_id, "n": f"{start} {end}", "s": date.fromisoformat(start), "e": date.fromisoformat(end)},
      )
    await self.session.execute(text("SET LOCAL session_replication_role = origin"))

  async def eu_trade(self, fiscal_year_end: str) -> None:
    """The nightly job saw EU trade in the räkenskapsår ending in that month."""
    await self.session.execute(
      text("INSERT INTO vat_eu_trade_fiscal_years (company_id, fiscal_year_end, has_eu_trade, checked_at) VALUES (:c, :y, true, now())"),
      {"c": self.company_id, "y": fiscal_year_end},
    )

  async def deadline(self, **columns: Any) -> str:
    """A moms deadline: Q2 2026, pending and overdue, unless a test says otherwise."""
    row: dict[str, Any] = {
      "company_id": self.company_id,
      "user_id": self.user_id,
      "title": "Momsdeklaration",
      "due_date": "2026-08-17",
      "deadline_type": "tax",
      "tax_deadline_type": "moms_quarterly",
      "tax_period": "2026-Q2",
      "is_completed": False,
      "completed_at": None,
      "status": "overdue",
      "notes": "Egen anteckning",
      **columns,
    }
    row["due_date"] = date.fromisoformat(row["due_date"])
    if row["completed_at"] is not None:
      row["completed_at"] = datetime.fromisoformat(row["completed_at"])
    names = ", ".join(row)
    values = ", ".join(f":{name}" for name in row)
    return str((await self.session.execute(text(f"INSERT INTO deadlines ({names}) VALUES ({values}) RETURNING id"), row)).scalar_one())

  async def deadlines(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM deadlines WHERE company_id = :c ORDER BY tax_period, created_at"), {"c": self.company_id})
    return [dict(row) for row in rows.mappings()]

  async def only_deadline(self) -> dict[str, Any]:
    (row,) = await self.deadlines()
    return row


MakeFiler = Callable[..., Awaitable[Filer]]


@pytest.fixture
def make_filer(session: AsyncSession, user: User) -> MakeFiler:
  async def make(entity_type: str = "aktiebolag", **settings: Any) -> Filer:
    company_id = await make_company(session, user, entity_type=entity_type)
    row = {
      "user_id": user.id,
      "company_id": company_id,
      "company_name": "Acme AB",
      "entity_type": entity_type,
      "fiscal_year_start_month": 1,
      "vat_taxable_base_over_40m": False,
      "vat_has_eu_trade": False,
      "vat_filing_method": "electronic",
      **settings,
    }
    await session.execute(text(f"INSERT INTO company_settings ({', '.join(row)}) VALUES ({', '.join(f':{name}' for name in row)})"), row)
    return Filer(session, company_id, user.id)

  return make


@pytest_asyncio.fixture
async def filer(make_filer: MakeFiler) -> Filer:
  return await make_filer()


@pytest_asyncio.fixture
async def broken(make_filer: MakeFiler) -> Filer:
  """Räkenskapsår July-June by the settings, none recorded."""
  return await make_filer(fiscal_year_start_month=7)


@pytest.fixture(autouse=True)
def _sandbox_guard(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, onboarding, "guard_sandbox", guard_sandbox)


@pytest.fixture
def voucher_vat_reads(monkeypatch: pytest.MonkeyPatch) -> None:
  """What voucher_vat_impact reads of tax (the skattekonto accounts) and reports (the chart's own classification: none),
  answered while the two are stubs."""

  async def tax_accounts(*_: Any) -> list[str]:
    return ["1630"]

  async def no_own_classification(session: Any, company_id: Any) -> dict[str, Any]:
    await session.execute(text("SELECT 1 FROM chart_of_accounts WHERE company_id = :c LIMIT 1"), {"c": company_id})
    return {"mappingByAccount": {}, "explicitAccounts": set()}

  fake_if_stubbed(monkeypatch, tax_service, "skattekonto_shape_accounts", tax_accounts)
  fake_if_stubbed(monkeypatch, vat_revenue_accounts, "fetch_dynamic_vat_accounts", no_own_classification)


@pytest_asyncio.fixture
async def accounted_sql(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  """Accounted's VAT functions as pg_temp twins (twins.py). The two helpers other modules own, tax's
  skattekonto_shape_accounts and invoicing's vat_invoice_deferral_shares, answer from them while they are stubs."""
  await twins.create_twins(session)
  fake_if_stubbed(monkeypatch, tax_service, "skattekonto_shape_accounts", twins.skattekonto_shape_accounts)
  fake_if_stubbed(monkeypatch, invoices_service, "vat_invoice_deferral_shares", twins.vat_invoice_deferral_shares)


@pytest.fixture(scope="module")
def scratch_url(worker_id: str) -> Iterator[str]:
  """A database of the module's own, for transactions that really commit and overlap."""
  with scratch_database(worker_id, "vat") as url:
    yield url


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  """A request with no signed-in user (requireAuth's 401)."""
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override
