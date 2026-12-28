"""The invoice list page's browser reads (api.invoices.list_reads, invoicing.web.02 and invoicing.delta.02): each answers what the supabase-js
query handed the page, for the active company only.

TestListRowsQueryShape is the counterpart of src/lib/invoices/__tests__/invoice-list-query-shape.test.ts (4 cases),
which read the page's queries out of its source: here the routes' answers pin the same four properties."""

from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.common.dates import today_iso_stockholm
from api.common.port_stub import PortStub
from api.invoices import list_reads
from api.models.user import User
from api.tests.invoicing.conftest import insert_invoice, set_role
from api.tests.ledger.conftest import anonymous, insert_entry, insert_period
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


PATHS = [
  "/invoices/list-rows",
  "/invoices/deduction-facts",
  "/invoices/register-facts",
  "/invoices/collection-cases",
  "/invoices/register-coverage",
]

LIST_COLUMNS = {
  *("id", "customer_id", "invoice_number", "external_invoice_number", "is_self_billed", "document_type", "status"),
  *("quote_status", "invoice_date", "due_date", "valid_until", "subtotal", "total", "total_sek", "currency"),
  *("ore_rounding", "credited_invoice_id", "credit_undone_at", "remaining_amount", "paid_at", "deduction_total"),
  *("journal_entry_id", "customer"),
}


@pytest.mark.parametrize("path", PATHS)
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

    # The page's `.range(from, to)`: consecutive pages are the same rows in the same order.
    first = (await client.get("/invoices/list-rows", params={"limit": 1000, "offset": 0})).json()["data"]
    rest = (await client.get("/invoices/list-rows", params={"limit": 1000, "offset": 1000})).json()["data"]
    assert (len(first), len(rest)) == (1000, 5)
    assert [r["id"] for r in first + rest] == [r["id"] for r in rows]

  async def test_answers_the_columns_the_list_reads_never_the_whole_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_invoice(session, company, user.id, status="sent", invoice_number="F1")

    [row] = (await client.get("/invoices/list-rows")).json()["data"]

    assert set(row) == LIST_COLUMNS
    assert row["customer"] == {"name": "Test AB"}

  async def test_reads_the_begaran_behind_each_invoice_for_the_rot_rut_column_and_filter(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    invoice = await insert_invoice(session, company, user.id, status="paid", invoice_number="F1")
    request = await _request(session, company, user, status="submitted")
    await _insert(session, "rot_rut_payout_request_items", request_id=request, invoice_id=invoice, requested_amount=Decimal(3000))

    facts = (await client.get("/invoices/deduction-facts")).json()["data"]

    [row] = facts["requests"]
    assert set(row) == {"id", "status", "created_at", "items"}
    assert (row["id"], row["status"]) == (str(request), "submitted")
    # The invoice's deduction_total is 0: its begäran history is read all the same.
    assert row["items"] == [{"invoice_id": str(invoice)}]
    assert facts["invoices"] == []

  async def test_reads_each_deduction_lines_kind_of_the_invoices_with_a_deduction(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    gron = await insert_invoice(session, company, user.id, status="paid", invoice_number="F1", deduction_total=Decimal(500))
    await _item(session, gron, 1)
    await _item(session, gron, 2, deduction_type="gron_teknik")
    bare = await insert_invoice(session, company, user.id, status="paid", invoice_number="F2", deduction_total=Decimal(900))
    await _item(session, bare, 1)
    without = await insert_invoice(session, company, user.id, status="paid", invoice_number="F3")
    await _item(session, without, 1, deduction_type="rot")

    facts = (await client.get("/invoices/deduction-facts")).json()["data"]

    # Only the lines that carry a kind, only the invoices whose deduction_total is above zero.
    assert facts["invoices"] == [
      {"id": str(gron), "deduction_lines": [{"deduction_type": "gron_teknik"}]},
      {"id": str(bare), "deduction_lines": []},
    ]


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

  async def test_kind_quote_reads_the_quotes_only(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_invoice(session, company, user.id, status="sent", invoice_number="F1")
    quote = await insert_invoice(session, company, user.id, status="draft", document_type="quote", invoice_number="O1")

    rows = (await client.get("/invoices/list-rows", params={"kind": "quote"})).json()["data"]

    assert [r["id"] for r in rows] == [str(quote)]

  async def test_from_and_to_read_one_fiscal_year_both_days_included(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    for number, day in [("F0", date(2024, 12, 31)), ("F1", date(2025, 1, 1)), ("F2", date(2025, 12, 31)), ("F3", date(2026, 1, 1))]:
      await insert_invoice(session, company, user.id, status="sent", invoice_number=number, invoice_date=day)

    rows = (await client.get("/invoices/list-rows", params={"from": "2025-01-01", "to": "2025-12-31"})).json()["data"]

    assert [r["invoice_number"] for r in rows] == ["F2", "F1"]

  @pytest.mark.parametrize("params", [{"from": "2025-13-01"}, {"to": "i år"}, {"limit": "-1"}, {"offset": "x"}])
  async def test_a_malformed_query_answers_400(self, client: httpx.AsyncClient, company: UUID, params: dict[str, str]) -> None:
    response = await client.get("/invoices/list-rows", params=params)
    assert response.status_code == 400
    assert "error" in response.json()

  async def test_another_companys_invoices_are_invisible(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    own = await insert_invoice(session, company, user.id, status="paid", invoice_number="F1")
    other = await make_company(session, user, name="Other AB", active=False)
    foreign = await insert_invoice(session, other, user.id, status="paid", invoice_number="F1")
    foreign_request = await _request(session, other, user)
    await _insert(session, "rot_rut_payout_request_items", request_id=foreign_request, invoice_id=foreign, requested_amount=Decimal(100))

    [row] = (await client.get("/invoices/list-rows")).json()["data"]

    assert row["id"] == str(own)
    assert (await client.get("/invoices/deduction-facts")).json()["data"] == {"requests": [], "invoices": []}

  async def test_a_failed_read_answers_500(self, client: httpx.AsyncClient, company: UUID) -> None:
    async def boom(*_a: Any, **_k: Any) -> Any:
      raise list_reads.DBAPIError("SELECT", None, Exception("connection reset"))

    with pytest.MonkeyPatch.context() as mp:
      mp.setattr(list_reads, "_list_rows", boom)
      response = await client.get("/invoices/list-rows")
    assert response.status_code == 500
    assert "error" in response.json()


class TestDeductionFacts:
  async def test_a_failed_read_answers_500(self, client: httpx.AsyncClient, company: UUID) -> None:
    async def boom(*_a: Any, **_k: Any) -> Any:
      raise list_reads.DBAPIError("SELECT", None, Exception("connection reset"))

    with pytest.MonkeyPatch.context() as mp:
      mp.setattr(list_reads, "_rows", boom)
      response = await client.get("/invoices/deduction-facts")
    assert response.status_code == 500
    assert "error" in response.json()


class TestRegisterFacts:
  async def _facts(self, client: httpx.AsyncClient, **params: str) -> dict[str, Any]:
    return (await client.get("/invoices/register-facts", params=params)).json()["data"]

  async def test_an_empty_company_has_neither(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert await self._facts(client) == {"any_row": False, "any_past_due": False}

  async def test_any_row_counts_every_kind_and_with_kind_quote_only_quotes(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_invoice(session, company, user.id, status="draft")
    assert (await self._facts(client))["any_row"] is True
    assert (await self._facts(client, kind="quote"))["any_row"] is False
    await insert_invoice(session, company, user.id, status="draft", document_type="quote")
    assert (await self._facts(client, kind="quote"))["any_row"] is True

  async def test_past_due_is_an_issued_invoice_behind_its_due_date_never_a_credit_note_or_a_draft(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    today = date.fromisoformat(today_iso_stockholm())
    yesterday = today - timedelta(days=1)
    await insert_invoice(session, company, user.id, status="sent", invoice_number="F1", due_date=today)
    await insert_invoice(session, company, user.id, status="draft", due_date=yesterday)
    await insert_invoice(session, company, user.id, status="cancelled", invoice_number="F2", due_date=yesterday)
    await insert_invoice(session, company, user.id, status="sent", invoice_number="K1", due_date=yesterday, total=Decimal(-100))
    assert (await self._facts(client))["any_past_due"] is False
    # Paid late counts: dröjsmålsränta is charged on it afterwards.
    await insert_invoice(session, company, user.id, status="paid", invoice_number="F3", due_date=yesterday)
    assert (await self._facts(client))["any_past_due"] is True

  async def test_a_failed_read_is_null_and_leaves_the_other_standing(self, client: httpx.AsyncClient, company: UUID) -> None:
    with pytest.MonkeyPatch.context() as mp:
      mp.setattr(list_reads, "_ANY_PAST_DUE_SQL", "SELECT nope FROM invoices")
      assert await self._facts(client) == {"any_row": False, "any_past_due": None}


class TestCollectionCases:
  async def test_a_company_without_cases_has_no_open_ones(self, client: httpx.AsyncClient, company: UUID) -> None:
    data = (await client.get("/invoices/collection-cases")).json()["data"]
    assert data["open"] == []

  async def test_answers_the_open_cases_and_the_ones_needing_a_person(self, client: httpx.AsyncClient, company: UUID) -> None:
    invoice, case = uuid4(), uuid4()
    asked: list[UUID] = []

    async def open_cases(_session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
      asked.append(company_id)
      return [{"invoice_id": invoice, "case_id": case, "stage": "reminder", "decision_kind": None, "in_collection": True, "display_name": "Acme"}]

    async def attention(_session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
      asked.append(company_id)
      return [{"case_id": case, "invoice_id": invoice, "reason": "sync_error"}]

    with pytest.MonkeyPatch.context() as mp:
      mp.setattr(list_reads, "collection_open_invoice_ids", open_cases)
      mp.setattr(list_reads, "collection_attention_case_ids", attention)
      data = (await client.get("/invoices/collection-cases")).json()["data"]
    assert asked == [company, company]
    assert data["open"][0]["invoice_id"] == str(invoice)
    assert data["open"][0]["in_collection"] is True
    assert data["attention"] == [{"case_id": str(case), "invoice_id": str(invoice), "reason": "sync_error"}]

  async def test_a_failed_or_unported_read_is_null_and_leaves_the_other_standing(self, client: httpx.AsyncClient, company: UUID) -> None:
    async def unported(*_a: Any) -> Any:
      raise PortStub("x")

    with pytest.MonkeyPatch.context() as mp:
      mp.setattr(list_reads, "collection_attention_case_ids", unported)
      assert (await client.get("/invoices/collection-cases")).json() == {"data": {"open": [], "attention": None}}


class TestRegisterCoverage:
  async def test_an_empty_register_is_complete_from_no_date_yet(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/invoices/register-coverage")).json() == {"data": {"covers_from": today_iso_stockholm(), "has_pre_register_invoices": False}}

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


class TestAsTheInvoicer:
  """The invoicing-only role lands on /invoices: it reads what its *_select_invoicer policies returned (invoices, their
  lines, customers), and the tables without one (begäran, collection cases, verifikat) as empty. Each case reads the same
  rows as the owner first."""

  async def test_lists_the_invoices_and_quotes_with_their_customers(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await insert_invoice(session, company, user.id, status="sent", invoice_number="F1")
    quote = await insert_invoice(session, company, user.id, document_type="quote", invoice_number="O1")
    other = await make_company(session, user, name="Other AB", active=False)
    await insert_invoice(session, other, user.id, status="sent", invoice_number="F1")
    await set_role(session, company, user.id, "invoicer")

    response = await client.get("/invoices/list-rows")

    assert response.status_code == 200
    assert {(r["id"], r["customer"]["name"]) for r in response.json()["data"]} == {(str(invoice), "Test AB"), (str(quote), "Test AB")}
    assert [r["id"] for r in (await client.get("/invoices/list-rows", params={"kind": "quote"})).json()["data"]] == [str(quote)]

  async def test_reads_the_deduction_lines_but_no_begaran(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    invoice = await insert_invoice(session, company, user.id, status="paid", invoice_number="F1", deduction_total=Decimal(3000))
    await _item(session, invoice, 1, deduction_type="rot")
    request = await _request(session, company, user, status="submitted")
    await _insert(session, "rot_rut_payout_request_items", request_id=request, invoice_id=invoice, requested_amount=Decimal(3000))
    lines = [{"id": str(invoice), "deduction_lines": [{"deduction_type": "rot"}]}]
    owner = (await client.get("/invoices/deduction-facts")).json()["data"]
    assert ([r["id"] for r in owner["requests"]], owner["invoices"]) == ([str(request)], lines)
    await set_role(session, company, user.id, "invoicer")

    response = await client.get("/invoices/deduction-facts")

    assert response.status_code == 200
    assert response.json() == {"data": {"requests": [], "invoices": lines}}

  async def test_reads_the_register_facts(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    yesterday = date.fromisoformat(today_iso_stockholm()) - timedelta(days=1)
    await insert_invoice(session, company, user.id, status="sent", invoice_number="F1", due_date=yesterday)
    await set_role(session, company, user.id, "invoicer")

    response = await client.get("/invoices/register-facts")

    assert response.status_code == 200
    assert response.json() == {"data": {"any_row": True, "any_past_due": True}}

  async def test_sees_no_collection_case(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    row = {"case_id": uuid4(), "invoice_id": uuid4()}

    async def cases(*_a: Any) -> list[dict[str, Any]]:
      return [row]

    with pytest.MonkeyPatch.context() as mp:
      mp.setattr(list_reads, "collection_open_invoice_ids", cases)
      mp.setattr(list_reads, "collection_attention_case_ids", cases)
      owner = (await client.get("/invoices/collection-cases")).json()["data"]
      assert (len(owner["open"]), len(owner["attention"])) == (1, 1)
      await set_role(session, company, user.id, "invoicer")
      response = await client.get("/invoices/collection-cases")
    assert response.status_code == 200
    assert response.json() == {"data": {"open": [], "attention": []}}

  async def test_learns_nothing_of_the_verifikat_before_the_register(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_invoice(session, company, user.id, status="sent", invoice_number="F1", invoice_date=date(2026, 7, 19))
    period = await insert_period(session, company, user.id)
    await insert_entry(session, company, user.id, period, [("1510", 1000, 0), ("3001", 0, 1000)], entry_date=date(2026, 3, 4), source_type="manual")
    assert (await client.get("/invoices/register-coverage")).json()["data"]["has_pre_register_invoices"] is True
    await set_role(session, company, user.id, "invoicer")

    response = await client.get("/invoices/register-coverage")

    assert response.status_code == 200
    assert response.json() == {"data": {"covers_from": "2026-07-19", "has_pre_register_invoices": False}}


async def test_the_single_segment_routes_are_not_shadowed_by_the_id_routes(client: httpx.AsyncClient, company: UUID) -> None:
  for path in PATHS:
    assert (await client.get(path)).status_code == 200
  assert (await client.get("/invoices/peppol-failed")).status_code == 200
