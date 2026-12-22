"""Ports of the supplier route and register export tests:

- src/app/api/suppliers/__tests__/route.test.ts (4: GET /suppliers)
- src/app/api/suppliers/[id]/__tests__/route.test.ts (10: GET and PUT /suppliers/{id})
- src/app/api/suppliers/__tests__/more-than-1000-rows.test.ts (3)
- src/app/api/export/customers/__tests__/route.test.ts (9: GET /export/customers)
- src/app/api/export/articles/__tests__/route.test.ts (4: GET /export/articles)
- src/app/api/export/suppliers/__tests__/route.test.ts (3: GET /export/suppliers)

The export cases that read the produced file wait for import_export's buildRegisterExport (and the article importer's
detectArticleColumns), so they are needs_stub. The masking each one pins is also checked on the route's row mapper,
which runs now.
"""

import io
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.customers.endpoints import customer_export_row
from api.models.user import User
from api.suppliers.endpoints import supplier_stats
from api.tests.parties.conftest import anonymous, insert_article, insert_customer, insert_row, insert_supplier, row
from api.tests.parties.owner_fakes import encrypt_personnummer
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

REGISTER_EXPORT = "api.sie.service.build_register_export"
DETECT_ARTICLE_COLUMNS = "api.sie.service.detect_article_columns"


def xlsx_rows(content: bytes) -> list[list[Any]]:
  from openpyxl import load_workbook

  sheet = load_workbook(io.BytesIO(content)).worksheets[0]
  return [list(r) for r in sheet.iter_rows(values_only=True)]


@pytest.mark.asyncio
class TestListSuppliers:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/suppliers")).status_code == 401

  async def test_lists_suppliers_for_the_active_company(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    alfa = await insert_supplier(session, company, user.id, name="Alfa AB")
    beta = await insert_supplier(session, company, user.id, name="Beta AB")
    res = await client.get("/suppliers")
    assert res.status_code == 200
    assert [s["id"] for s in res.json()["data"]] == [str(alfa), str(beta)]

  async def test_hides_api_archived_suppliers_filters_on_archived_at_is_null(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    archived = await insert_supplier(session, company, user.id, name="Arkiverad AB")
    await session.execute(text("UPDATE suppliers SET archived_at = now(), is_active = false WHERE id = :id"), {"id": archived})
    assert (await client.get("/suppliers")).json()["data"] == []

  async def test_returns_the_error_envelope_when_the_query_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    # The TS's queued 42P01: the relation is gone.
    await session.execute(text("ALTER TABLE suppliers RENAME TO suppliers_gone"))
    res = await client.get("/suppliers")
    assert res.status_code >= 400
    assert res.json()["error"]


async def supplier_invoice(session: AsyncSession, company: UUID, user: User, supplier: UUID, n: int, **values: Any) -> None:
  await insert_row(
    session,
    "supplier_invoices",
    {
      "user_id": user.id,
      "company_id": company,
      "supplier_id": supplier,
      "arrival_number": n,
      "supplier_invoice_number": f"L{n}",
      "invoice_date": date(2026, 3, 1),
      "due_date": date(2026, 3, 31),
      **values,
    },
  )


@pytest.mark.asyncio
class TestGetSupplier:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", f"/suppliers/{uuid4()}")).status_code == 401

  async def test_returns_404_when_the_supplier_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get(f"/suppliers/{uuid4()}")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "SUPPLIER_NOT_FOUND"

  async def test_groups_stats_per_invoice_currency_instead_of_summing_across_currencies(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    supplier = await insert_supplier(session, company, user.id)
    # Amounts are invoice-currency: a EUR + SEK mix must never collapse into one number.
    await supplier_invoice(session, company, user, supplier, 1, status="registered", total=1000, remaining_amount=600, paid_amount=400, currency="EUR")
    await supplier_invoice(session, company, user, supplier, 2, status="paid", total=500, remaining_amount=0, paid_amount=500, currency="EUR")
    await supplier_invoice(session, company, user, supplier, 3, status="registered", total=2000, remaining_amount=2000, paid_amount=0, currency="SEK")
    # Credited invoices contribute to total_paid but not outstanding.
    await supplier_invoice(session, company, user, supplier, 4, status="credited", total=300, remaining_amount=300, paid_amount=0, currency="SEK")
    res = await client.get(f"/suppliers/{supplier}")
    assert res.status_code == 200
    stats = res.json()["data"]["stats"]
    assert stats["invoice_count"] == 4
    assert stats["by_currency"] == [
      {"currency": "EUR", "total_outstanding": 600, "total_paid": 900},
      {"currency": "SEK", "total_outstanding": 2000, "total_paid": 0},
    ]

  async def test_counts_as_outstanding_what_the_ledger_reads_as_open_the_four_statuses(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    supplier = await insert_supplier(session, company, user.id)
    # A reversed or disputed invoice keeps a remainder that no ledger reads as open.
    for n, status in enumerate(("registered", "overdue", "reversed", "disputed"), start=1):
      await supplier_invoice(session, company, user, supplier, n, status=status, total=100, remaining_amount=100, paid_amount=0, currency="SEK")
    res = await client.get(f"/suppliers/{supplier}")
    assert res.json()["data"]["stats"]["by_currency"] == [{"currency": "SEK", "total_outstanding": 200, "total_paid": 0}]

  async def test_defaults_a_missing_invoice_currency_to_sek(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    supplier = await insert_supplier(session, company, user.id)
    # supplier_invoices.currency is NOT NULL now, so the blank currency is an empty string here; also pins the öre
    # rounding (roundOre).
    await supplier_invoice(session, company, user, supplier, 1, status="registered", total=100, remaining_amount=Decimal("100.005"), paid_amount=0, currency="")
    res = await client.get(f"/suppliers/{supplier}")
    assert res.json()["data"]["stats"]["by_currency"] == [{"currency": "SEK", "total_outstanding": 100.01, "total_paid": 0}]
    # The TS's own row (currency null) through the same aggregation.
    assert supplier_stats([{"status": "registered", "total": 100, "remaining_amount": 100.005, "paid_amount": 0, "currency": None}])["by_currency"] == [
      {"currency": "SEK", "total_outstanding": 100.01, "total_paid": 0}
    ]

  @pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
  async def test_answers_404_for_an_id_that_is_not_a_uuid(self, client: httpx.AsyncClient, company: UUID, method: str) -> None:
    res = await client.request(method, "/suppliers/new", json={"city": "Lund"} if method == "PUT" else None)
    assert (res.status_code, res.json()["error"]["code"]) == (404, "SUPPLIER_NOT_FOUND")


@pytest.mark.asyncio
class TestUpdateSupplier:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "PUT", f"/suppliers/{uuid4()}", json={"city": "Lund"})).status_code == 401

  async def test_returns_400_for_an_invalid_email(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.put(f"/suppliers/{uuid4()}", json={"email": "not-an-email"})).status_code == 400

  async def test_returns_404_when_the_supplier_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.put(f"/suppliers/{uuid4()}", json={"city": "Lund"})
    assert (res.status_code, res.json()["error"]["code"]) == (404, "SUPPLIER_NOT_FOUND")

  async def test_saves_through_the_shared_service_clearing_and_account_number_included(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    supplier = await insert_supplier(session, company, user.id, name="Elnät AB")
    sent = {"name": "Elnät AB", "city": "Lund", "clearing_number": "8327", "account_number": "1234567"}
    res = await client.put(f"/suppliers/{supplier}", json=sent)
    assert res.status_code == 200
    assert res.json()["data"]["city"] == "Lund"
    assert sent.items() <= (await row(session, "suppliers", supplier)).items()

  async def test_refuses_to_rename_an_archived_supplier(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    supplier = await insert_supplier(session, company, user.id, name="Elnät AB")
    await session.execute(text("UPDATE suppliers SET archived_at = '2026-05-01T00:00:00Z' WHERE id = :id"), {"id": supplier})
    res = await client.put(f"/suppliers/{supplier}", json={"name": "Nytt namn AB"})
    assert (res.status_code, res.json()["error"]["code"]) == (400, "VALIDATION_ERROR")
    assert (await row(session, "suppliers", supplier))["name"] == "Elnät AB"


@pytest.mark.asyncio
class TestMoreThan1000Rows:
  """The lists and totals read every row (Accounted's ended at PostgREST's first 1,000)."""

  async def test_get_suppliers_returns_every_supplier_ordered_by_name_then_id(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await session.execute(
      text("""
        INSERT INTO suppliers (user_id, company_id, name, supplier_type)
        SELECT :u, :c, CASE WHEN i = 1001 THEN 'Alfa AB' ELSE 'Beta AB' END, 'swedish_business' FROM generate_series(1, 1001) i
      """),
      {"u": user.id, "c": company},
    )
    res = await client.get("/suppliers")
    assert res.status_code == 200
    suppliers = res.json()["data"]
    assert len(suppliers) == 1001
    assert suppliers[0]["name"] == "Alfa AB"
    rest = [s["id"] for s in suppliers[1:]]
    assert rest == sorted(rest)

  async def test_the_invoice_list_and_the_suppliers_totals_cover_every_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    supplier = await insert_supplier(session, company, user.id, name="Alfa AB")
    await session.execute(
      text("""
        INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
          status, total, remaining_amount, paid_amount, currency)
        SELECT :u, :c, :s, i, 'L' || i, DATE '2026-09-01', DATE '2026-10-01', 'approved', 100, 100, 0, 'SEK' FROM generate_series(1, 1001) i
      """),
      {"u": user.id, "c": company, "s": supplier},
    )
    listed = await client.get("/supplier-invoices")
    assert listed.status_code == 200
    assert len(listed.json()["data"]) == 1001

    stats = (await client.get(f"/suppliers/{supplier}")).json()["data"]["stats"]
    assert stats["invoice_count"] == 1001
    assert stats["by_currency"][0]["total_outstanding"] == 100100


CUSTOMER = {
  "name": "Acme AB",
  "customer_number": "1001",
  "customer_type": "swedish_business",
  "org_number": "5560217780",
  "email": "kontakt@acme.se",
  "phone": "0701234567",
  "address_line1": "Storgatan 1",
  "postal_code": "11122",
  "city": "Göteborg",
  "country": "Sweden",
  "vat_number": "SE556021778001",
  "default_payment_terms": 30,
}


@pytest.mark.asyncio
class TestExportCustomers:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/export/customers")).status_code == 401

  @pytest.mark.needs_stub(REGISTER_EXPORT)
  async def test_returns_an_xlsx_customer_register(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_customer(session, company, user.id, **CUSTOMER)
    res = await client.get("/export/customers")
    assert res.status_code == 200
    assert "spreadsheetml" in res.headers["content-type"]
    assert "kunder-" in res.headers["content-disposition"]
    rows = xlsx_rows(res.content)
    assert rows[0][0] == "Namn"
    assert "Acme AB" in rows[1]

  @pytest.mark.needs_stub(REGISTER_EXPORT)
  async def test_exports_the_customer_number(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_customer(session, company, user.id, **CUSTOMER)
    rows = xlsx_rows((await client.get("/export/customers")).content)
    header = rows[0]
    assert "Kundnummer" in header
    # Appended, so the established column positions are untouched.
    assert header[0] == "Namn"
    assert rows[1][header.index("Kundnummer")] == "1001"

  @pytest.mark.needs_stub(REGISTER_EXPORT)
  async def test_returns_a_csv_with_bom_when_format_is_csv(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_customer(session, company, user.id, **CUSTOMER)
    res = await client.get("/export/customers", params={"format": "csv"})
    assert res.status_code == 200
    assert "text/csv" in res.headers["content-type"]
    assert res.content[:3] == b"\xef\xbb\xbf"
    assert "Göteborg" in res.content.decode("utf-8")

  @pytest.mark.needs_stub(REGISTER_EXPORT)
  async def test_masks_an_encrypted_personal_number_never_ciphertext_never_the_full_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    stored = encrypt_personnummer("19900101-1234")
    await insert_customer(
      session,
      company,
      user.id,
      **{**CUSTOMER, "name": "Anna Andersson", "customer_type": "individual", "org_number": None, "vat_number": None, "personal_number": stored},
    )
    rows = xlsx_rows((await client.get("/export/customers")).content)
    assert "********-1234" in rows[1]
    assert stored not in str(rows)
    assert "19900101" not in str(rows)

  @pytest.mark.needs_stub(REGISTER_EXPORT)
  async def test_falls_back_to_a_placeholder_mask_when_the_stored_value_cannot_be_decrypted(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    garbage = "ab" * 40
    await insert_customer(
      session,
      company,
      user.id,
      **{**CUSTOMER, "name": "Berit Bengtsson", "customer_type": "individual", "org_number": None, "vat_number": None, "personal_number": garbage},
    )
    res = await client.get("/export/customers", params={"format": "csv"})
    assert res.status_code == 200
    assert "********-????" in res.content.decode("utf-8")
    assert garbage not in res.content.decode("utf-8")

  @pytest.mark.needs_stub(REGISTER_EXPORT)
  async def test_keeps_the_raw_org_number_for_business_customers(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_customer(session, company, user.id, **CUSTOMER)
    res = await client.get("/export/customers", params={"format": "csv"})
    assert "5560217780" in res.content.decode("utf-8")

  @pytest.mark.needs_stub(REGISTER_EXPORT)
  async def test_masks_an_org_number_that_is_a_personnummer_on_a_business_row_too(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_customer(session, company, user.id, **{**CUSTOMER, "name": "Bertil Bengtsson Bygg", "org_number": "19900101-1234", "vat_number": None})
    res = await client.get("/export/customers", params={"format": "csv"})
    assert res.status_code == 200
    assert "********-1234" in res.content.decode("utf-8")
    assert "19900101" not in res.content.decode("utf-8")


class TestCustomerExportRowMasking:
  """The identifier cell of the export cases above, on the route's row mapper (runs while the build is a stub)."""

  def test_masks_an_encrypted_personal_number(self) -> None:
    stored = encrypt_personnummer("19900101-1234")
    cells = customer_export_row({**CUSTOMER, "customer_type": "individual", "org_number": None, "personal_number": stored})
    assert cells[1] == "********-1234"
    assert stored not in str(cells) and "19900101" not in str(cells)

  def test_falls_back_to_the_placeholder_mask(self) -> None:
    assert customer_export_row({**CUSTOMER, "customer_type": "individual", "org_number": None, "personal_number": "ab" * 40})[1] == "********-????"

  def test_keeps_a_business_org_number_and_masks_a_personnummer_one(self) -> None:
    assert customer_export_row(CUSTOMER)[1] == "5560217780"
    assert customer_export_row({**CUSTOMER, "org_number": "19900101-1234"})[1] == "********-1234"
    assert customer_export_row(CUSTOMER)[-1] == "1001"


ARTICLE = {
  "article_number": "100",
  "name": "Webdesign",
  "name_en": "Web design",
  "type": "tjanst",
  "unit": "st",
  "price_excl_vat": 1200,
  "vat_rate": 25,
  "currency": "EUR",
  "revenue_account": "3001",
  "cost_price": 400,
  "ean": "7350000000001",
  "notes": "Kommentar med åäö",
}


@pytest.mark.asyncio
class TestExportArticles:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/export/articles")).status_code == 401

  @pytest.mark.needs_stub(REGISTER_EXPORT)
  @pytest.mark.needs_stub(DETECT_ARTICLE_COLUMNS)
  async def test_returns_an_xlsx_workbook_whose_headers_round_trip_through_the_importer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    from api.sie import service as sie_service

    await insert_article(session, company, user.id, **ARTICLE)
    res = await client.get("/export/articles")
    assert res.status_code == 200
    assert "spreadsheetml" in res.headers["content-type"]
    disposition = res.headers["content-disposition"]
    assert "attachment" in disposition and "artiklar-acme-ab" in disposition and ".xlsx" in disposition
    rows = xlsx_rows(res.content)
    headers = [str(h) for h in rows[0]]
    detected = sie_service.detect_article_columns(headers)  # type: ignore[attr-defined]
    assert detected["confidence"] >= 0.8
    assert detected["name_col"] >= 0
    assert detected["price_col"] is not None and detected["vat_rate_col"] is not None and detected["revenue_account_col"] is not None
    valuta = headers.index("Valuta")
    assert rows[1][valuta] == "EUR"
    assert headers[detected["price_col"]] == "Försäljningspris"

  @pytest.mark.needs_stub(REGISTER_EXPORT)
  async def test_returns_a_utf8_bom_csv_when_format_is_csv(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_article(session, company, user.id, **ARTICLE)
    res = await client.get("/export/articles", params={"format": "csv"})
    assert res.status_code == 200
    assert "text/csv" in res.headers["content-type"]
    assert ".csv" in res.headers["content-disposition"]
    assert res.content[:3] == b"\xef\xbb\xbf"
    assert "Webdesign" in res.content.decode("utf-8")


@pytest.mark.asyncio
class TestExportSuppliers:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/export/suppliers")).status_code == 401

  @pytest.mark.needs_stub(REGISTER_EXPORT)
  async def test_returns_an_xlsx_supplier_register_with_banking_columns(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_supplier(session, company, user.id, name="Leverantör AB", org_number="5560217780", city="Malmö", bankgiro="5050-1055")
    res = await client.get("/export/suppliers")
    assert res.status_code == 200
    assert "leverantorer-" in res.headers["content-disposition"]
    rows = xlsx_rows(res.content)
    assert "Bankgiro" in rows[0] and "Valuta" in rows[0]
    assert "Leverantör AB" in rows[1]


@pytest.mark.asyncio
class TestExportOrder:
  """The TS pages the register, so names (which repeat) are ordered by id too (accounted#58). One case per register."""

  @pytest.fixture
  def exported(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    ids: list[str] = []

    def build(spec: list[dict[str, Any]], **_: Any) -> dict[str, Any]:
      ids.extend(r["id"] for r in spec[0]["rows"])
      return {"buffer": b"x", "content_type": "text/csv; charset=utf-8", "filename": "register.csv"}

    monkeypatch.setattr("api.sie.service.build_register_export", build)
    return ids

  @pytest.mark.parametrize(("register", "insert"), [("customers", insert_customer), ("suppliers", insert_supplier), ("articles", insert_article)])
  async def test_reads_in_a_total_order_name_then_id(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, exported: list[str], register: str, insert: Any
  ) -> None:
    ids = [uuid4() for _ in range(6)]
    for row_id in sorted(ids, reverse=True):
      await insert(session, company, user.id, id=row_id, name="Samma AB")
    first = await insert(session, company, user.id, name="Alfa AB")
    res = await client.get(f"/export/{register}")
    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-store"
    assert res.headers["content-disposition"].startswith("attachment;")
    assert exported == [str(first), *(str(i) for i in sorted(ids))]
