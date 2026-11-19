"""Port of src/app/api/invoices/next-number/__tests__/route.test.ts (5): GET /invoices/next-number.

The TS queued the peek RPC's answer and the company_settings read on a mock. Here the RPC is ported
(api.invoices.numbering.peek_next_invoice_number) and both read the company_settings row the test writes.
"""

from uuid import UUID

import httpx
import pytest
from api.invoices import endpoints
from api.models.user import User
from api.tests.invoicing.conftest import upsert_settings
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def test_returns_401_when_not_authenticated(app: FastAPI, company: UUID) -> None:
  assert (await anonymous(app, "GET", "/invoices/next-number?document_type=quote")).status_code == 401


async def test_returns_400_on_an_unknown_document_type(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.get("/invoices/next-number?document_type=receipt")
  assert res.status_code == 400
  assert res.json()["error"] == "invalid document_type"


async def test_previews_the_f_series_through_the_peek_rpc_for_invoices(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await upsert_settings(session, company, user.id, invoice_prefix="F-", next_invoice_number=12)
  calls: list[tuple[object, ...]] = []
  real = endpoints.peek_next_invoice_number

  async def spy(*args: object) -> object:
    calls.append(args[1:])
    return await real(*args)  # type: ignore[arg-type]

  monkeypatch.setattr(endpoints, "peek_next_invoice_number", spy)
  res = await client.get("/invoices/next-number")
  assert res.status_code == 200
  assert res.json()["data"]["preview"] == "F-012"
  assert calls == [(company, "invoice")]
  # A preview consumes nothing.
  assert (await session.execute(text("SELECT next_invoice_number FROM company_settings WHERE company_id = :c"), {"c": company})).scalar_one() == 12


async def test_previews_the_of_series_from_company_settings_for_quotes_without_touching_the_f_series(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await upsert_settings(session, company, user.id, next_quote_number=7)
  calls: list[object] = []
  monkeypatch.setattr(endpoints, "peek_next_invoice_number", lambda *a: calls.append(a))
  res = await client.get("/invoices/next-number?document_type=quote")
  assert res.status_code == 200
  assert res.json()["data"]["preview"] == "OF-007"
  assert calls == []


async def test_returns_a_null_preview_for_quotes_when_the_company_has_no_settings_row_yet(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID
) -> None:
  await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
  res = await client.get("/invoices/next-number?document_type=quote")
  assert res.status_code == 200
  assert res.json()["data"]["preview"] is None
