"""Ports of the payout-request cases of src/app/api/rot-rut/__tests__/routes.test.ts (6 of 26: GET
/rot-rut/payout-requests and PATCH /rot-rut/payout-requests/{id}) and gron-teknik-routes.test.ts (1 of 7: the
type=gron_teknik filter), over real begäran rows. The full-approval mirror onto the items (untested in Accounted) and
the non-uuid id get cases of their own. The eligible, payout-file and settle cases are in
test_rot_rut_payout_file_and_settle_routes.py.
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.invoicing.conftest import insert_invoice
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

REQUEST_ID = UUID("9a000000-0000-4000-8000-000000000001")
URL = f"/rot-rut/payout-requests/{REQUEST_ID}"


async def insert_request(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  """makePayoutRequestRow: a generated ROT begäran of 3 000 kr."""
  values: dict[str, Any] = {
    "id": REQUEST_ID,
    "company_id": company,
    "user_id": user.id,
    "deduction_type": "rot",
    "name": "ROT 2026-07-02",
    "status": "generated",
    "requested_total": 3000,
    "file_name": "rot_begaran_2026-07-02.xml",
    **columns,
  }
  await session.execute(text(f"INSERT INTO rot_rut_payout_requests ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return values["id"]


async def insert_request_item(session: AsyncSession, company: UUID, user: User, amount: int, request_id: UUID = REQUEST_ID) -> UUID:
  invoice_id = await insert_invoice(session, company, user.id, status="sent", invoice_number=f"F-{uuid4().hex[:6]}", deduction_total=amount)
  item_id = uuid4()
  await session.execute(
    text("INSERT INTO rot_rut_payout_request_items (id, request_id, invoice_id, requested_amount) VALUES (:id, :r, :i, :a)"),
    {"id": item_id, "r": request_id, "i": invoice_id, "a": amount},
  )
  return item_id


async def request_row(session: AsyncSession) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM rot_rut_payout_requests WHERE id = :id"), {"id": REQUEST_ID})).mappings().one())


class TestList:
  async def test_lists_requests(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_request(session, company, user)
    await insert_request_item(session, company, user, 3000)
    res = await client.get("/rot-rut/payout-requests")
    assert res.status_code == 200
    data = res.json()["data"]
    assert len(data) == 1
    assert data[0]["items"][0]["requested_amount"] == 3000
    assert data[0]["items"][0]["invoice"]["status"] == "sent"
    # Explicit projection: never the customer through the invoice join.
    assert "customer_id" not in data[0]["items"][0]["invoice"]

  async def test_accepts_the_gron_teknik_filter_and_lists_what_the_column_holds(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_request(session, company, user)
    res = await client.get("/rot-rut/payout-requests", params={"type": "gron_teknik"})
    assert res.status_code == 200
    assert res.json()["data"] == []

  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "GET", "/rot-rut/payout-requests")).status_code == 401


class TestPatch:
  async def test_returns_404_for_an_unknown_request(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.patch(URL, json={"status": "submitted"})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ROT_RUT_REQUEST_NOT_FOUND"

  async def test_answers_a_non_uuid_id_with_the_uuid_cast_error(self, client: httpx.AsyncClient, company: UUID) -> None:
    # .maybeSingle() kept the 22P02 apart from not-found: errorResponse maps it to VALIDATION_ERROR.
    res = await client.patch("/rot-rut/payout-requests/not-a-uuid", json={"status": "submitted"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"

  async def test_rejects_an_invalid_transition(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_request(session, company, user, status="paid", decided_total=3000)
    res = await client.patch(URL, json={"status": "submitted"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ROT_RUT_INVALID_STATUS_TRANSITION"

  async def test_requires_decided_total_for_partially_paid(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_request(session, company, user, status="submitted")
    res = await client.patch(URL, json={"status": "partially_paid"})
    assert res.status_code == 400
    assert res.json()["error"]["details"]["reason"] == "decided_total krävs för delvis beviljad"

  async def test_marks_a_generated_request_as_submitted(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_request(session, company, user)
    res = await client.patch(URL, json={"status": "submitted"})
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "submitted"
    assert (await request_row(session))["submitted_at"] is not None

  async def test_records_a_rejection_with_decided_total_0(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_request(session, company, user, status="submitted")
    res = await client.patch(URL, json={"status": "rejected"})
    assert res.status_code == 200
    assert res.json()["data"]["status"] == "rejected"
    row = await request_row(session)
    assert (float(row["decided_total"]), row["decided_at"] is not None) == (0, True)

  async def test_full_approval_mirrors_the_requested_amounts_onto_the_items(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_request(session, company, user, status="submitted")
    item = await insert_request_item(session, company, user, 3000)
    res = await client.patch(URL, json={"status": "paid"})
    assert res.status_code == 200
    assert res.json()["data"]["decided_total"] == 3000
    decided = await session.scalar(text("SELECT decided_amount FROM rot_rut_payout_request_items WHERE id = :id"), {"id": item})
    assert float(decided) == 3000
