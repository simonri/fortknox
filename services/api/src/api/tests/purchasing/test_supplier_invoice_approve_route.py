"""Ports of src/app/api/supplier-invoices/[id]/approve/__tests__/route.test.ts (5) and route.overdue.test.ts (5):
POST /supplier-invoices/{id}/approve.

The invoice is a row; `approvals` records the payload the route handed update_rows and the events it emitted. The
optimistic-concurrency loser is a concurrent approval landing between the route's read and its write.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.events.bus import event_bus
from api.models.user import User
from api.supplier_invoices import action_endpoints
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.si_fakes import insert_si
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PAST = "2000-01-01"
FUTURE = "2999-01-01"


@dataclass
class Approvals:
  payloads: list[dict[str, Any]] = field(default_factory=list)
  events: list[Any] = field(default_factory=list)
  interleave: Any = None


@pytest.fixture
def approvals(monkeypatch: pytest.MonkeyPatch) -> Approvals:
  a = Approvals()
  real = action_endpoints.update_rows

  async def update(session: Any, table: str, values: Any, where: str, params: Any = None, **kwargs: Any) -> Any:
    a.payloads.append(dict(values))
    if a.interleave is not None:
      await a.interleave()
    return await real(session, table, values, where, params, **kwargs)

  async def emit(evt: Any, *args: Any, **kwargs: Any) -> None:
    a.events.append(evt)

  monkeypatch.setattr(action_endpoints, "update_rows", update)
  monkeypatch.setattr(event_bus, "emit", emit)
  return a


def url(invoice_id: str) -> str:
  return f"/supplier-invoices/{invoice_id}/approve"


# ── route.test.ts ───────────────────────────────────────────────────────────────────────────────────────────────────


async def test_returns_401_when_not_authenticated(app: FastAPI) -> None:
  res = await anonymous(app, "POST", url(str(uuid4())))
  assert res.status_code == 401


async def test_returns_404_when_invoice_not_found(client: httpx.AsyncClient, company: UUID) -> None:
  res = await client.post(url(str(uuid4())))
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "SI_NOT_FOUND"


async def test_returns_400_when_invoice_is_not_in_registered_status(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  invoice = await insert_si(session, company, user.id, status="approved", approved_at="2026-01-01T08:00:00Z")
  res = await client.post(url(invoice))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_APPROVE_NOT_REGISTERED"


async def test_approves_registered_invoice(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, approvals: Approvals) -> None:
  invoice = await insert_si(session, company, user.id, status="registered", due_date=FUTURE)
  res = await client.post(url(invoice))
  assert res.status_code == 200
  data = res.json()["data"]
  assert data["id"] == invoice
  assert data["status"] == "approved"
  assert data["approved_at"]


async def test_emits_supplier_invoice_approved_event(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, approvals: Approvals) -> None:
  invoice = await insert_si(session, company, user.id, status="registered", due_date=FUTURE)
  res = await client.post(url(invoice))
  assert res.status_code == 200
  assert [e.type for e in approvals.events] == ["supplier_invoice.approved"]
  assert approvals.events[0].payload.user_id == str(user.id)


# ── route.overdue.test.ts (#1206) ───────────────────────────────────────────────────────────────────────────────────


async def test_approves_an_overdue_invoice_and_keeps_the_overdue_label_while_late(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, approvals: Approvals
) -> None:
  invoice = await insert_si(session, company, user.id, status="overdue", due_date=PAST, remaining_amount=1000)
  res = await client.post(url(invoice))
  assert res.status_code == 200
  assert len(approvals.payloads) == 1
  assert approvals.payloads[0]["status"] == "overdue"
  assert isinstance(approvals.payloads[0]["approved_at"], str)


async def test_lands_on_approved_when_the_invoice_is_no_longer_past_due(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, approvals: Approvals
) -> None:
  invoice = await insert_si(session, company, user.id, status="overdue", due_date=FUTURE, remaining_amount=1000)
  res = await client.post(url(invoice))
  assert res.status_code == 200
  assert approvals.payloads[0]["status"] == "approved"


async def test_stamps_approved_at_when_approving_a_registered_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, approvals: Approvals
) -> None:
  invoice = await insert_si(session, company, user.id, status="registered", due_date=FUTURE)
  res = await client.post(url(invoice))
  assert res.status_code == 200
  assert approvals.payloads[0]["status"] == "approved"
  assert isinstance(approvals.payloads[0]["approved_at"], str)


async def test_refuses_when_the_optimistic_concurrency_update_matches_no_row(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, approvals: Approvals
) -> None:
  invoice = await insert_si(session, company, user.id, status="registered", due_date=FUTURE)

  async def other_approval() -> None:
    await session.execute(text("UPDATE supplier_invoices SET status = 'approved', approved_at = now() WHERE id = :id"), {"id": invoice})

  approvals.interleave = other_approval
  res = await client.post(url(invoice))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_APPROVE_NOT_REGISTERED"
  assert approvals.events == []


async def test_refuses_a_second_approval_of_an_already_attested_overdue_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, approvals: Approvals
) -> None:
  invoice = await insert_si(session, company, user.id, status="overdue", due_date=PAST, remaining_amount=1000, approved_at="2026-01-01T08:00:00Z")
  res = await client.post(url(invoice))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_APPROVE_NOT_REGISTERED"
  assert approvals.payloads == []
