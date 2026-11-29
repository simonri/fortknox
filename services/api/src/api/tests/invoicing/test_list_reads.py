"""The invoice list page's browser reads (api.invoices.list_reads, invoicing.web.02): each answers what the supabase-js
query handed the page, for the active company only.

TestListRowsQueryShape is the counterpart of src/lib/invoices/__tests__/invoice-list-query-shape.test.ts (3 cases),
which read the page's query out of its source: here the route's answer pins the same three properties."""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.invoices import list_reads
from api.models.user import User
from api.tests.invoicing.conftest import insert_invoice
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def _insert(session: AsyncSession, table: str, **values: Any) -> UUID:
  values = {"id": uuid4(), **values}
  await session.execute(text(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return values["id"]


async def _item(session: AsyncSession, invoice: UUID, sort_order: int, **columns: Any) -> UUID:
  return await _insert(
    session,
    "invoice_items",
    invoice_id=invoice,
    sort_order=sort_order,
    description="Arbete",
    quantity=Decimal(1),
    unit="st",
    unit_price=Decimal(100),
    line_total=Decimal(100),
    vat_rate=Decimal(25),
    **columns,
  )


async def _request(session: AsyncSession, company: UUID, user: User, **columns: Any) -> UUID:
  return await _insert(
    session,
    "rot_rut_payout_requests",
    company_id=company,
    user_id=user.id,
    deduction_type="rot",
    name="ROT 2026-07",
    requested_total=Decimal(3000),
    file_name="rot.xml",
    **columns,
  )


@pytest.mark.parametrize("path", ["/invoices/list-rows", "/invoices/register-coverage", "/invoices/calendar-rows"])
async def test_every_route_answers_401_without_a_signed_in_user(app: FastAPI, company: UUID, path: str) -> None:
  assert (await anonymous(app, "GET", path)).status_code == 401


class TestListRowsQueryShape:
  async def test_paginates_beyond_the_postgrest_row_cap_with_a_stable_total_order(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    # Past PostgREST's 1000-row page: every row comes back once, invoice_date desc then id desc.
    await session.execute(
      text("""
        INSERT INTO invoices (id, user_id, company_id, invoice_number, invoice_date, due_date, status, currency,
                              subtotal, vat_amount, total, vat_rate, vat_treatment)
        SELECT gen_random_uuid(), CAST(:u AS uuid), CAST(:c AS uuid), 'F' || n, DATE '2026-01-01' + (n % 7), DATE '2026-03-01',
               'sent', 'SEK', 100, 25, 125, 25, 'standard_25'
        FROM generate_series(1, 1005) AS n
      """),
      {"u": str(user.id), "c": str(company)},
    )

    rows = (await client.get("/invoices/list-rows")).json()["data"]

    assert len(rows) == 1005
    assert len({r["id"] for r in rows}) == 1005
    keys = [(r["invoice_date"], r["id"]) for r in rows]
    assert keys == sorted(keys, reverse=True)

  async def test_embeds_the_begaran_behind_each_invoice_for_the_rot_rut_column_and_filter(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    invoice = await insert_invoice(session, company, user.id, status="paid", invoice_number="F1")
    request = await _request(session, company, user, status="submitted")
    await _insert(session, "rot_rut_payout_request_items", request_id=request, invoice_id=invoice, requested_amount=Decimal(3000))
    plain = await insert_invoice(session, company, user.id, status="sent", invoice_number="F2")

    rows = {r["id"]: r for r in (await client.get("/invoices/list-rows")).json()["data"]}

    [item] = rows[str(invoice)]["rot_rut_items"]
    assert set(item) == {"request"}
    assert set(item["request"]) == {"id", "status", "created_at"}
    assert item["request"]["id"] == str(request)
    assert item["request"]["status"] == "submitted"
    assert rows[str(plain)]["rot_rut_items"] == []
    assert rows[str(plain)]["customer"] == {"name": "Test AB"}

  async def test_embeds_each_deduction_lines_kind_so_a_gron_teknik_invoice_never_reads_att_begara(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    gron = await insert_invoice(session, company, user.id, status="paid", invoice_number="F1")
    await _item(session, gron, 1)
    await _item(session, gron, 2, deduction_type="gron_teknik")
    without = await insert_invoice(session, company, user.id, status="paid", invoice_number="F2")
    await _item(session, without, 1)

    rows = {r["id"]: r for r in (await client.get("/invoices/list-rows")).json()["data"]}

    # Only the lines that carry a kind; an invoice with none is still listed, with an empty embed.
    assert rows[str(gron)]["deduction_lines"] == [{"deduction_type": "gron_teknik"}]
    assert rows[str(without)]["deduction_lines"] == []


class TestListRows:
  async def test_returns_the_invoice_columns_and_a_null_customer_for_a_deleted_one(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    invoice = await insert_invoice(session, company, user.id, customer_id=None, invoice_number="F9", invoice_date=date(2026, 6, 1))

    [row] = (await client.get("/invoices/list-rows")).json()["data"]

    assert row["id"] == str(invoice)
    assert row["invoice_number"] == "F9"
    assert row["total"] == 12500
    assert row["customer"] is None

  async def test_another_companys_invoices_are_invisible(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    own = await insert_invoice(session, company, user.id, status="paid", invoice_number="F1")
    other = await make_company(session, user, name="Other AB", active=False)
    foreign = await insert_invoice(session, other, user.id, status="paid", invoice_number="F1")
    foreign_request = await _request(session, other, user)
    await _insert(session, "rot_rut_payout_request_items", request_id=foreign_request, invoice_id=foreign, requested_amount=Decimal(100))

    [row] = (await client.get("/invoices/list-rows")).json()["data"]

    assert row["id"] == str(own)
    assert row["rot_rut_items"] == []

  async def test_a_failed_read_answers_500(self, client: httpx.AsyncClient, company: UUID) -> None:
    async def boom(*_a: Any, **_k: Any) -> Any:
      raise list_reads.DBAPIError("SELECT", None, Exception("connection reset"))

    with pytest.MonkeyPatch.context() as mp:
      mp.setattr(list_reads, "_list_rows", boom)
      response = await client.get("/invoices/list-rows")
    assert response.status_code == 500
    assert "error" in response.json()


class TestCalendarRows:
  async def test_lists_every_invoice_by_due_date_with_its_customers_name(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    late = await insert_invoice(session, company, user.id, invoice_number="F2", due_date=date(2026, 7, 1))
    early = await insert_invoice(session, company, user.id, invoice_number="F1", customer_id=None, due_date=date(2026, 6, 1))
    other = await make_company(session, user, name="Other AB", active=False)
    await insert_invoice(session, other, user.id, invoice_number="F1", due_date=date(2026, 5, 1))

    response = await client.get("/invoices/calendar-rows")

    assert response.status_code == 200
    rows = response.json()["data"]
    assert [(r["id"], r["customer"]) for r in rows] == [(str(early), None), (str(late), {"name": "Test AB"})]
    assert rows[0]["total"] == 12500

  async def test_a_failed_read_answers_500(self, client: httpx.AsyncClient, company: UUID) -> None:
    with pytest.MonkeyPatch.context() as mp:
      mp.setattr(list_reads, "_CALENDAR_ROWS_SQL", "SELECT 1 / 0")
      response = await client.get("/invoices/calendar-rows")
    assert response.status_code == 500
    assert "error" in response.json()


class TestRegisterCoverage:
  async def test_an_empty_register_has_no_boundary(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/invoices/register-coverage")).json() == {"data": {"covers_from": None, "has_pre_register_invoices": False}}

  async def test_returns_the_first_real_invoice_date(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_invoice(session, company, user.id, status="sent", invoice_number="F1", invoice_date=date(2026, 3, 2))
    await insert_invoice(session, company, user.id, status="draft", invoice_date=date(2026, 1, 1))

    data = (await client.get("/invoices/register-coverage")).json()["data"]

    assert data == {"covers_from": "2026-03-02", "has_pre_register_invoices": False}

  async def test_a_failed_lookup_is_unknown_never_complete(self, client: httpx.AsyncClient, company: UUID) -> None:
    async def boom(*_a: Any, **_k: Any) -> Any:
      raise list_reads.DBAPIError("SELECT", None, Exception("connection reset"))

    with pytest.MonkeyPatch.context() as mp:
      mp.setattr(list_reads, "fetch_invoice_register_coverage", boom)
      response = await client.get("/invoices/register-coverage")
    assert response.status_code == 200
    assert response.json() == {"data": {"covers_from": None, "has_pre_register_invoices": False}}


async def test_the_single_segment_routes_are_not_shadowed_by_the_id_routes(client: httpx.AsyncClient, company: UUID) -> None:
  assert (await client.get("/invoices/list-rows")).status_code == 200
  assert (await client.get("/invoices/register-coverage")).status_code == 200
  assert (await client.get("/invoices/calendar-rows")).status_code == 200
  assert (await client.get("/invoices/peppol-failed")).status_code == 200
