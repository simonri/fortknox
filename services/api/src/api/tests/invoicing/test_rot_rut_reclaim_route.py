"""Port of src/app/api/rot-rut/payout-requests/[id]/reclaim/__tests__/route.test.ts (POST reclaim, 6 cases) over real
begäran rows, a booked invoice and the real engine: where the TS mocked reclaimRotRutRefusal, the case reaches the same
outcome through the real reclaim_rot_rut_refusal port."""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.ledger.conftest import insert_entry, insert_period
from api.tests.invoicing.conftest import insert_invoice
from api.tests.invoicing.test_rot_rut_payout_request_routes import REQUEST_ID, insert_request, request_row
from api.tests.ledger.conftest import anonymous
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def posted_entry(session: AsyncSession, company: UUID, user: User, lines: list[tuple[str, Any, Any]]) -> UUID:
  """A posted verifikat in the 2020 period, series Z (the engine numbers its own vouchers in A)."""
  period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c AND period_start = '2020-01-01'"), {"c": company})).scalar()
  period = period or await insert_period(session, company, user.id, start=date(2020, 1, 1), end=date(2020, 12, 31))
  entry, _ = await insert_entry(session, company, user.id, period, lines, entry_date=date(2020, 6, 15), voucher_series="Z")
  return entry

URL = f"/rot-rut/payout-requests/{REQUEST_ID}/reclaim"
BODY = {"booking_date": "2020-08-21"}


async def booked_invoice(session: AsyncSession, company: UUID, user: User, deduction: int = 2000, **columns: Any) -> UUID:
  """A paid ROT invoice whose registration verifikat (in the 2020 period) carries the deduction on 1513."""
  entry = await posted_entry(session, company, user, [("1510", 10500, 0), ("1513", deduction, 0), ("3001", 0, 10000), ("2611", 0, 2500)])
  values: dict[str, Any] = {
    "status": "paid",
    "invoice_number": f"F-{uuid4().hex[:6]}",
    "deduction_total": deduction,
    "paid_amount": Decimal(10500),
    "remaining_amount": Decimal(0),
    "journal_entry_id": entry,
    **columns,
  }
  return await insert_invoice(session, company, user.id, **values)


async def add_item(session: AsyncSession, invoice_id: UUID, requested: int, decided: int | None = None, reclaimed: int | None = None) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO rot_rut_payout_request_items (request_id, invoice_id, requested_amount, decided_amount, reclaimed_amount)
        VALUES (:r, :i, :a, :d, :rc) RETURNING id
      """),
      {"r": REQUEST_ID, "i": invoice_id, "a": requested, "d": decided, "rc": reclaimed},
    )
  ).scalar_one()


DECIDED = {"decided_at": datetime(2020, 8, 20, tzinfo=UTC)}


class TestReclaim:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", URL, json=BODY)).status_code == 401

  async def test_returns_400_on_an_invalid_body(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(URL, json={"booking_date": "yesterday"})).status_code == 400

  async def test_returns_404_when_the_request_is_not_in_the_company(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post(URL, json=BODY)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ROT_RUT_REQUEST_NOT_FOUND"

  async def test_maps_service_refusals_to_their_structured_codes(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    # Two ärenden decided as one total: the split is Skatteverket's, never guessed.
    await insert_request(session, company, user, status="partially_paid", requested_total=4000, decided_total=2000, **DECIDED)
    await add_item(session, await booked_invoice(session, company, user), 2000)
    await add_item(session, await booked_invoice(session, company, user), 2000)
    res = await client.post(URL, json=BODY)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ROT_RUT_RECLAIM_SPLIT_UNKNOWN"

    # Every leg already applied under a voucher: 409.
    voucher = await posted_entry(session, company, user, [("1510", 2000, 0), ("1513", 0, 2000)])
    await session.execute(text("DELETE FROM rot_rut_payout_request_items WHERE request_id = :r"), {"r": REQUEST_ID})
    await session.execute(
      text("UPDATE rot_rut_payout_requests SET requested_total = 2000, decided_total = 0, status = 'rejected', reclaim_journal_entry_id = :v WHERE id = :r"),
      {"v": voucher, "r": REQUEST_ID},
    )
    await add_item(session, await booked_invoice(session, company, user), 2000, reclaimed=2000)
    conflict = await client.post(URL, json=BODY)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "ROT_RUT_RECLAIM_ALREADY_DONE"

  async def test_books_the_reclaim_with_the_caller_as_acting_user_and_the_body_date(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_request(session, company, user, status="rejected", requested_total=2000, decided_total=0, **DECIDED)
    invoice = await booked_invoice(session, company, user, invoice_number="2026-002")
    await add_item(session, invoice, 2000)
    res = await client.post(URL, json=BODY)
    assert res.status_code == 200
    data = res.json()["data"]
    assert (data["reclaimed_total"], data["invoices"]) == (
      2000,
      [{"invoice_id": str(invoice), "invoice_number": "2026-002", "reclaimed_amount": 2000, "remaining_amount": 2000, "status": "partially_paid"}],
    )
    entry = (await session.execute(text("SELECT * FROM journal_entries WHERE id = :id"), {"id": UUID(data["journal_entry_id"])})).mappings().one()
    assert (entry["entry_date"], entry["user_id"], entry["source_type"], entry["status"]) == (date(2020, 8, 21), user.id, "rot_rut_reclaim", "posted")
    lines = (
      await session.execute(text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY account_number"), {"id": entry["id"]})
    ).all()
    assert [(acct, float(d), float(c)) for acct, d, c in lines] == [("1510", 2000, 0), ("1513", 0, 2000)]
    assert (await request_row(session))["reclaim_journal_entry_id"] == entry["id"]
    inv = (await session.execute(text("SELECT status, remaining_amount, deduction_reclaimed_total FROM invoices WHERE id = :id"), {"id": invoice})).one()
    assert (inv.status, float(inv.remaining_amount), float(inv.deduction_reclaimed_total)) == ("partially_paid", 2000, 2000)

  async def test_answers_an_error_when_the_engine_refuses_to_book(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_request(session, company, user, status="rejected", requested_total=2000, decided_total=0, **DECIDED)
    await add_item(session, await booked_invoice(session, company, user), 2000)
    # No fiscal period covers 2031.
    res = await client.post(URL, json={"booking_date": "2031-01-15"})
    assert res.status_code >= 400
    assert (await request_row(session))["reclaim_journal_entry_id"] is None
