"""Port of src/app/api/invoices/next-number/__tests__/route.test.ts (8): GET /invoices/next-number.

The TS queued the series status RPC's answer and the company_settings read on a mock. Here the RPC is ported
(api.invoices.numbering.invoice_number_series_status) and reads the settings and invoices the test writes.
"""

from uuid import UUID

import httpx
import pytest
from api.bookkeeping.journal_rpc import RpcError
from api.invoices import numbering
from api.models.user import User
from api.tests.invoicing.conftest import insert_invoice, upsert_settings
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


class SeriesReads:
  """The arguments of every invoice_number_series_status call; the real function still runs."""

  def __init__(self) -> None:
    self.calls: list[tuple[object, ...]] = []


@pytest.fixture
def series_reads(monkeypatch: pytest.MonkeyPatch) -> SeriesReads:
  spy = SeriesReads()
  real = numbering.invoice_number_series_status

  async def record(session: AsyncSession, *args: object) -> object:
    spy.calls.append(args)
    return await real(session, *args)  # type: ignore[arg-type]

  monkeypatch.setattr(numbering, "invoice_number_series_status", record)
  return spy


async def test_previews_the_number_the_series_would_issue_for_invoices(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, series_reads: SeriesReads
) -> None:
  await upsert_settings(session, company, user.id, invoice_prefix="F-", next_invoice_number=12)
  res = await client.get("/invoices/next-number")
  assert res.status_code == 200
  assert res.json()["data"] == {"preview": "F-012", "behind": False}
  assert series_reads.calls == [(company, "invoice", None, None)]
  # A preview consumes nothing.
  assert (await session.execute(text("SELECT next_invoice_number FROM company_settings WHERE company_id = :c"), {"c": company})).scalar_one() == 12


async def test_says_when_the_series_is_behind_and_which_number_continues_it(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
) -> None:
  await upsert_settings(session, company, user.id, invoice_prefix=None, next_invoice_number=1)
  await insert_invoice(session, company, user.id, status="sent", invoice_number="114647")
  res = await client.get("/invoices/next-number")
  assert res.status_code == 200
  assert res.json()["data"] == {"preview": None, "behind": True, "highest_number": "114647", "first_allowed": 114648, "continue_number": "114648"}


async def test_reads_the_pf_series_for_proformas(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, series_reads: SeriesReads
) -> None:
  await upsert_settings(session, company, user.id, invoice_prefix="F-", next_invoice_number=12, next_proforma_number=3)
  res = await client.get("/invoices/next-number?document_type=proforma")
  assert res.json()["data"]["preview"] == "PF-003"
  assert [call[1] for call in series_reads.calls] == ["proforma"]


async def test_answers_a_failed_series_read_with_the_structured_error(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  async def refuse(*args: object) -> object:
    raise RpcError("unauthorized: caller is not a member of company", "42501")

  monkeypatch.setattr(numbering, "invoice_number_series_status", refuse)
  assert (await client.get("/invoices/next-number")).status_code == 403


async def test_previews_the_of_series_from_company_settings_for_quotes_without_touching_the_f_series(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, series_reads: SeriesReads
) -> None:
  await upsert_settings(session, company, user.id, next_quote_number=7)
  res = await client.get("/invoices/next-number?document_type=quote")
  assert res.status_code == 200
  assert res.json()["data"]["preview"] == "OF-007"
  assert series_reads.calls == []


async def test_returns_a_null_preview_for_quotes_when_the_company_has_no_settings_row_yet(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID
) -> None:
  await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
  res = await client.get("/invoices/next-number?document_type=quote")
  assert res.status_code == 200
  assert res.json()["data"]["preview"] is None
