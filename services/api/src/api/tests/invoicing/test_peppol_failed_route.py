"""Port of src/app/api/invoices/peppol-failed/__tests__/route.test.ts (3): GET /invoices/peppol-failed.

The TS queued the peppol_failed_invoice_ids RPC's answer on the session client. Here the RPC is ported
(api.invoices.peppol_failed_invoices) and reads the deliveries the test inserts; the "never a service-role client"
assertion is the read's membership check on the request's acting user.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.common.db import DBContext, set_session_context
from api.invoices import peppol_failed_invoices
from api.models.user import User
from api.parties.rpc import RpcError
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing.conftest import insert_invoice
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def insert_peppol_delivery(session: AsyncSession, company: UUID, user_id: UUID, invoice_id: UUID, status: str) -> None:
  await session.execute(
    text("""
      INSERT INTO peppol_deliveries (company_id, user_id, invoice_id, recipient_scheme, recipient_identifier, customization_id, profile_id,
                                     filename, xml_payload, xml_sha256, status, retention_expires_at)
      VALUES (:c, :u, :i, '0007', '5560000000', 'urn:cen.eu:en16931:2017', 'urn:fdc:peppol.eu:2017:poacc:billing:01:1.0',
              'invoice.xml', '<Invoice/>', encode(sha256(convert_to('<Invoice/>', 'UTF8')), 'hex'), :s,
              (SELECT p.retention_expires_at FROM fiscal_periods p JOIN invoices i ON i.id = :i WHERE p.company_id = :c
                 AND i.invoice_date BETWEEN p.period_start AND p.period_end ORDER BY p.period_end DESC LIMIT 1))
    """),
    {"c": company, "u": user_id, "i": invoice_id, "s": status},
  )


@contextmanager
def spy_rpc(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[Any, ...]]]:
  calls: list[tuple[Any, ...]] = []
  real = peppol_failed_invoices.peppol_failed_invoice_ids

  async def spy(session: AsyncSession, company_id: Any, limit: Any = 200) -> Any:
    calls.append((company_id, limit))
    return await real(session, company_id, limit)

  monkeypatch.setattr(peppol_failed_invoices, "peppol_failed_invoice_ids", spy)
  yield calls


async def test_returns_401_when_the_caller_is_not_authenticated(app: FastAPI, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  with spy_rpc(monkeypatch) as calls:
    assert (await anonymous(app, "GET", "/invoices/peppol-failed")).status_code == 401
  assert calls == []


async def test_returns_the_ids_of_the_active_companys_invoices_whose_latest_delivery_failed_read_on_the_session_client(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
  await insert_fiscal_period(session, user.id, company)  # a Peppol delivery's retention basis
  first = await insert_invoice(session, company, user.id, status="sent", invoice_number="F001")
  await insert_peppol_delivery(session, company, user.id, first, "failed")
  second = await insert_invoice(session, company, user.id, status="overdue", invoice_number="F002")
  await insert_peppol_delivery(session, company, user.id, second, "no_route")
  with spy_rpc(monkeypatch) as calls:
    res = await client.get("/invoices/peppol-failed")
  assert res.status_code == 200
  assert res.headers["Cache-Control"] == "private, no-store"
  assert sorted(res.json()["data"]) == sorted([str(first), str(second)])
  # The membership-checked read for the session's company, as the request's user.
  assert calls == [(company, 200)]
  # A caller without an acting user (the service role) gets nothing.
  await set_session_context(session, DBContext())
  assert await peppol_failed_invoices.peppol_failed_invoice_ids(session, company) == []


async def test_answers_the_canonical_error_envelope_when_the_read_fails(client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
  async def failing(*args: Any) -> Any:
    raise RpcError("connection reset", "08006")

  monkeypatch.setattr(peppol_failed_invoices, "peppol_failed_invoice_ids", failing)
  res = await client.get("/invoices/peppol-failed")
  assert res.status_code >= 500
  assert isinstance(res.json()["error"]["code"], str)
