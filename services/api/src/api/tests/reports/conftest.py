"""Shared fixtures for the report route tests: the signed-in user's company with a 2026 räkenskapsår, and rows written past
the triggers, where Accounted's tests queued a mocked Supabase client."""

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pypdfium2
import pytest
import pytest_asyncio
from api.common.route_context import request_user
from api.models.user import User
from api.sie import service as sie_service
from api.tests.fixtures.accounted_opening_sql import use_accounted_opening_sql
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def pdf_text(res: httpx.Response) -> str:
  """What a PDF answer prints, every run of space-like characters one space."""
  document = pypdfium2.PdfDocument(res.content)
  return " ".join(" ".join(page.get_textpage().get_text_bounded() for page in document).split())


@dataclass
class Books:
  session: AsyncSession
  company_id: UUID
  user_id: UUID
  period_id: UUID
  _voucher: int = 0
  _types: dict[str, dict[str, str]] = field(default_factory=dict)

  async def insert(self, table: str, **columns: Any) -> str:
    """One row of the company, written past the triggers: stored states no door would write today."""
    if table not in self._types:
      rows = await self.session.execute(
        text("SELECT column_name, udt_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = :t"), {"t": table}
      )
      self._types[table] = {row.column_name: row.udt_name for row in rows}
    types = self._types[table]
    row = {"id": str(uuid4()), "company_id": self.company_id, "user_id": self.user_id, **columns}
    row = {k: v for k, v in row.items() if k in types or k in columns}
    params: dict[str, Any] = {}
    for name, value in row.items():
      if isinstance(value, str) and types[name] == "date":
        value = date.fromisoformat(value)
      elif isinstance(value, str) and types[name] == "timestamptz":
        value = datetime.fromisoformat(value)
      elif types[name] == "jsonb" and value is not None:
        value = json.dumps(value)
      params[name] = value
    values = ", ".join(f"CAST(:{n} AS jsonb)" if types[n] == "jsonb" else f":{n}" for n in params)
    await self.session.execute(text("SET LOCAL session_replication_role = replica"))
    await self.session.execute(text(f"INSERT INTO {table} ({', '.join(params)}) VALUES ({values})"), params)
    await self.session.execute(text("SET LOCAL session_replication_role = origin"))
    return str(row.get("id"))

  async def verifikat(self, entry_date: str, *lines: tuple[str, Any, Any], dimensions: dict[str, str] | None = None, **columns: Any) -> str:
    """A posted verifikat: its lines are (account, debit, credit). The ledger summaries follow through their trigger."""
    self._voucher += 1
    entry_id = await self.insert(
      "journal_entries",
      **{
        "fiscal_period_id": self.period_id,
        "entry_date": entry_date,
        "status": "posted",
        "source_type": "manual",
        "voucher_series": "A",
        "voucher_number": self._voucher,
        "description": "Verifikat",
        **columns,
      },
    )
    for account, debit, credit in lines:
      await self.insert(
        "journal_entry_lines",
        journal_entry_id=entry_id,
        account_number=account,
        debit_amount=debit,
        credit_amount=credit,
        currency="SEK",
        dimensions=dimensions or {},
      )
    # The summaries were built by triggers the rows went past: read the journal lines instead.
    await self.session.execute(text("DELETE FROM ledger_account_days_companies WHERE company_id = :c"), {"c": self.company_id})
    return entry_id

  async def customer(self, name: str = "Acme AB") -> str:
    return await self.insert("customers", name=name, customer_type="swedish_business")

  async def invoice(self, customer_id: str, number: str, total: Any, **columns: Any) -> str:
    return await self.insert(
      "invoices",
      **{
        "customer_id": customer_id,
        "invoice_number": number,
        "invoice_date": "2026-05-01",
        "due_date": "2026-06-01",
        "currency": "SEK",
        "subtotal": total,
        "vat_amount": 0,
        "total": total,
        "paid_amount": 0,
        "vat_treatment": "standard_25",
        "vat_rate": 25,
        "status": "sent",
        "document_type": "invoice",
        **columns,
      },
    )

  async def accounts(self, **names: str) -> None:
    """Chart rows: k1930="Företagskonto"."""
    for key, name in names.items():
      number = key.removeprefix("k")
      await self.insert(
        "chart_of_accounts",
        account_number=number,
        account_name=name,
        account_class=int(number[0]),
        account_group=number[:2],
        account_type="asset",
        normal_balance="debit",
      )

  async def settings(self, **columns: Any) -> None:
    await self.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": self.company_id})
    await self.insert("company_settings", **{"company_name": "Testbolaget AB", "org_number": "5566778899", **columns})

  async def role(self, role: str) -> None:
    await self.session.execute(
      text("UPDATE company_members SET role = :r WHERE company_id = :c AND user_id = :u"), {"r": role, "c": self.company_id, "u": self.user_id}
    )


@pytest_asyncio.fixture
async def books(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> Books:
  use_accounted_opening_sql(monkeypatch)
  company_id = await make_company(session, user, name="Testbolaget AB")
  made = Books(session, company_id, user.id, await insert_fiscal_period(session, user.id, company_id))
  await made.settings()
  return made


@pytest.fixture(autouse=True)
def ledger_leases(monkeypatch: pytest.MonkeyPatch) -> list[str]:
  """The purposes the complete-ledger lease of a file export was taken for. The lease itself is import_export's (a stub until it
  lands), and the route wrapper's own tests cover it, as Accounted's did."""
  taken: list[str] = []

  async def with_sie_period_read(_session: Any, _company_id: Any, purpose: str, fn: Any) -> Any:
    taken.append(purpose)
    return await fn()

  monkeypatch.setattr(sie_service, "with_sie_period_read", with_sie_period_read)
  return taken


@pytest_asyncio.fixture
async def anonymous(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
  """A client with no signed-in user (requireAuth's 401)."""
  override = app.dependency_overrides.pop(request_user, None)
  async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
    yield anon
  if override is not None:
    app.dependency_overrides[request_user] = override
