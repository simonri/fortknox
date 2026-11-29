"""Port of src/app/api/supplier-invoices/[id]/bank-entered/__tests__/route.test.ts (9, its it.each one case here too):
POST /supplier-invoices/{id}/bank-entered ("Inlagd i banken", #2220).

The invoice is a row; `marks` records the payload and WHERE the service handed update_rows, so the compare-and-set on
the eligibility read is assertable. The race is a payment landing between the read and the write.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.accounts.ops import DbResult
from api.models.user import User
from api.supplier_invoices import manage
from api.supplier_invoices.rpc_common import RpcRaise
from api.tests.ledger.conftest import anonymous
from api.tests.purchasing.si_fakes import insert_si, rows
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@dataclass
class Marks:
  payloads: list[dict[str, Any]] = field(default_factory=list)
  wheres: list[str] = field(default_factory=list)
  params: list[dict[str, Any]] = field(default_factory=list)
  interleave: Any = None
  error: Exception | None = None


@pytest.fixture
def marks(monkeypatch: pytest.MonkeyPatch) -> Marks:
  m = Marks()
  real = manage.update_rows

  async def update(session: Any, table: str, values: Any, where: str, params: Any = None, **kwargs: Any) -> Any:
    m.payloads.append(dict(values))
    m.wheres.append(where)
    m.params.append(dict(params or {}))
    if m.interleave is not None:
      await m.interleave()
    if m.error is not None:
      return DbResult(rows=[], error=m.error)  # type: ignore[arg-type]
    return await real(session, table, values, where, params, **kwargs)

  monkeypatch.setattr(manage, "update_rows", update)
  return m


def url(invoice_id: str) -> str:
  return f"/supplier-invoices/{invoice_id}/bank-entered"


async def test_returns_401_when_not_authenticated(app: FastAPI) -> None:
  assert (await anonymous(app, "POST", url(str(uuid4())), json={"entered": True})).status_code == 401


async def test_returns_400_when_the_body_carries_no_boolean(client: httpx.AsyncClient, company: UUID, marks: Marks) -> None:
  assert (await client.post(url(str(uuid4())), json={"entered": "yes"})).status_code == 400
  assert marks.payloads == []


async def test_returns_404_when_the_invoice_does_not_exist_in_the_company(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, marks: Marks
) -> None:
  from api.tests.tenancy.conftest import make_company

  other = await make_company(session, user, name="Annat AB", active=False)
  foreign = await insert_si(session, other, user.id, status="approved", approved_at="2026-01-01T08:00:00Z")
  res = await client.post(url(foreign), json={"entered": True})
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "SI_NOT_FOUND"
  assert marks.payloads == []


async def test_marks_an_approved_invoice_and_returns_the_timestamp(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, marks: Marks
) -> None:
  invoice = await insert_si(session, company, user.id, status="approved", approved_at="2026-01-01T08:00:00Z")
  res = await client.post(url(invoice), json={"entered": True})
  assert res.status_code == 200
  data = res.json()["data"]
  assert data["id"] == invoice
  assert isinstance(data["bank_entered_at"], str)
  # Only the mark is written: no status, amount or payment field moves.
  assert list(marks.payloads[0]) == ["bank_entered_at"]
  assert isinstance(marks.payloads[0]["bank_entered_at"], str)
  # Compare-and-set on the eligibility the read established.
  assert "status = ANY(:statuses)" in marks.wheres[0]
  assert marks.params[0]["statuses"] == ["approved", "overdue", "partially_paid"]
  assert "is_credit_note = false" in marks.wheres[0]


async def test_keeps_the_first_timestamp_when_marking_an_already_marked_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, marks: Marks
) -> None:
  invoice = await insert_si(session, company, user.id, status="overdue", bank_entered_at="2026-09-01T08:00:00.000Z")
  res = await client.post(url(invoice), json={"entered": True})
  assert res.status_code == 200
  assert marks.payloads[0]["bank_entered_at"].startswith("2026-09-01T08:00:00")


async def test_clears_the_mark_without_any_status_guard(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, marks: Marks) -> None:
  invoice = await insert_si(session, company, user.id, status="paid", remaining_amount=0, paid_amount=12500)
  # The clear_supplier_invoice_bank_entered trigger drops the mark on a payment, so it is set on the settled row here.
  await session.execute(text("ALTER TABLE supplier_invoices DISABLE TRIGGER USER"))
  await session.execute(text("UPDATE supplier_invoices SET bank_entered_at = '2026-09-01T08:00:00Z' WHERE id = :id"), {"id": invoice})
  await session.execute(text("ALTER TABLE supplier_invoices ENABLE TRIGGER USER"))
  res = await client.post(url(invoice), json={"entered": False})
  assert res.status_code == 200
  assert res.json()["data"]["bank_entered_at"] is None
  assert marks.payloads[0] == {"bank_entered_at": None}
  assert "statuses" not in marks.params[0]


@pytest.mark.parametrize(("invoice_status", "is_credit_note"), [("registered", False), ("paid", False), ("credited", False), ("approved", True)])
async def test_refuses_to_mark_an_ineligible_invoice(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, marks: Marks, invoice_status: str, is_credit_note: bool
) -> None:
  if is_credit_note:
    # An approved credit note predates supplier_invoices_credit_note_not_payable (NOT VALID): lifted for this case.
    await session.execute(text("ALTER TABLE supplier_invoices DROP CONSTRAINT supplier_invoices_credit_note_not_payable"))
  invoice = await insert_si(session, company, user.id, status=invoice_status, is_credit_note=is_credit_note)
  res = await client.post(url(invoice), json={"entered": True})
  assert res.status_code == 400
  error = res.json()["error"]
  assert error["code"] == "SI_BANK_ENTERED_NOT_PAYABLE"
  assert error["details"]["currentStatus"] == invoice_status
  assert marks.payloads == []


async def test_refuses_when_the_compare_and_set_matches_no_row(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, marks: Marks
) -> None:
  invoice = await insert_si(session, company, user.id, status="approved", approved_at="2026-01-01T08:00:00Z")

  async def payment_lands() -> None:
    await session.execute(text("UPDATE supplier_invoices SET status = 'paid', remaining_amount = 0 WHERE id = :id"), {"id": invoice})

  marks.interleave = payment_lands
  res = await client.post(url(invoice), json={"entered": True})
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SI_BANK_ENTERED_NOT_PAYABLE"
  assert res.json()["error"]["details"]["reason"] == "race"
  assert (await rows(session, "SELECT bank_entered_at FROM supplier_invoices WHERE id = :id", id=invoice))[0]["bank_entered_at"] is None


async def test_surfaces_a_database_error_from_the_update(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, marks: Marks) -> None:
  invoice = await insert_si(session, company, user.id, status="approved", approved_at="2026-01-01T08:00:00Z")
  marks.error = RpcRaise("permission denied", "42501")
  res = await client.post(url(invoice), json={"entered": True})
  assert res.status_code >= 400
  assert res.status_code != 200
