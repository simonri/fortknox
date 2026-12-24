"""Ports of the deadline route tests: src/app/api/deadlines/[id]/__tests__/route.test.ts,
deadlines/[id]/complete/__tests__/route.test.ts and tax-deadlines/generate/__tests__/route.test.ts, plus the list and
create routes, which had none."""

from collections.abc import Callable
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous
from api.tests.tax.conftest import Clock, Database, utc
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

UNKNOWN_ID = "6f1c0a52-3b7e-4c1d-9a8e-2b4d5e6f7a80"
FILED_AT = "2026-11-02T08:00:00Z"


class TestListAndCreate:
  async def test_lists_by_due_date_with_the_customer_and_never_dismissed_or_another_companys(
    self, client: httpx.AsyncClient, db: Database, user: User, company: UUID
  ) -> None:
    customer = await db.customer(company)
    later = await db.deadline(company, due_date="2026-12-20", customer_id=customer, due_time="14:30:00")
    done = await db.system_deadline(company, "f_skatt", "2026-12", "2026-12-14", is_completed=True, linked_report_period={"year": 2026, "month": 12})
    await db.deadline(company, dismissed_at=FILED_AT)
    await db.deadline(await make_company(db.session, user, name="Annat AB", active=False))

    async def listed(query: str = "") -> list[dict[str, Any]]:
      response = await client.get(f"/deadlines{query}")
      assert response.status_code == 200
      return response.json()["data"]

    rows = await listed()
    assert [row["id"] for row in rows] == [done, later]
    assert (rows[0]["customer"], rows[0]["linked_report_period"], rows[0]["due_date"]) == (None, {"year": 2026, "month": 12}, "2026-12-14")
    assert (rows[1]["customer"], rows[1]["due_time"]) == ({"id": customer, "name": "Kund AB"}, "14:30:00")
    for query, expected in (("?status=pending", [later]), ("?status=completed", [done]), ("?type=tax", [done]), ("?from=2026-12-15", [later])):
      assert [row["id"] for row in await listed(query)] == expected, query
    assert [row["id"] for row in await listed("?status=all&to=2026-12-14")] == [done]

  async def test_an_unreadable_date_is_the_database_error(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get("/deadlines?from=igår")).status_code == 500

  async def test_creates_the_users_own_deadline(self, client: httpx.AsyncClient, db: Database, user: User, company: UUID) -> None:
    body = {"title": "Styrelsemöte", "due_date": "2026-12-03", "deadline_type": "other", "notes": ""}
    response = await client.post("/deadlines", json=body)
    assert response.status_code == 200
    row = await db.one("deadlines", response.json()["data"]["id"])
    assert row is not None
    assert (row["company_id"], row["user_id"], row["source"], row["priority"], row["notes"]) == (company, user.id, "user", "normal", None)

  async def test_a_create_without_a_title_is_400(self, client: httpx.AsyncClient, db: Database, company: UUID) -> None:
    assert (await client.post("/deadlines", json={"due_date": "2026-12-03", "deadline_type": "other"})).status_code == 400
    assert await db.rows("deadlines", company) == []

  async def test_needs_a_sign_in(self, app: FastAPI) -> None:
    for method, url in (("GET", "/deadlines"), ("POST", "/deadlines"), ("GET", f"/deadlines/{UNKNOWN_ID}")):
      assert (await anonymous(app, method, url)).status_code == 401

  async def test_gets_one_of_the_companys_own(self, client: httpx.AsyncClient, db: Database, user: User, company: UUID) -> None:
    own = await db.deadline(company)
    foreign = await db.deadline(await make_company(db.session, user, name="Annat AB", active=False))
    assert (await client.get(f"/deadlines/{own}")).json()["data"]["title"] == "Möte med revisorn"
    assert (await client.get(f"/deadlines/{foreign}")).status_code == 404


class TestPage:
  """GET /deadlines/page, the Viktiga datum page's supabase-js reads (Fortknox-only; Accounted had no test of them)."""

  async def test_lists_the_deadlines_with_customer_and_source_document(
    self, client: httpx.AsyncClient, db: Database, user: User, company: UUID, clock: Clock
  ) -> None:
    customer = await db.customer(company)
    document = await db.insert(
      "document_attachments", company_id=company, user_id=user.id, file_name="avtal.pdf", storage_path="a/avtal.pdf", sha256_hash="0" * 64
    )
    later = await db.deadline(company, due_date="2026-12-20", customer_id=customer, source_document_id=document)
    done = await db.system_deadline(company, "f_skatt", "2026-12", "2026-12-14", is_completed=True)
    await db.deadline(company, dismissed_at=FILED_AT)
    await db.deadline(await make_company(db.session, user, name="Annat AB", active=False))

    response = await client.get("/deadlines/page")
    assert response.status_code == 200
    rows = response.json()["data"]["deadlines"]
    assert [row["id"] for row in rows] == [done, later]
    assert (rows[0]["customer"], rows[0]["source_document"], rows[0]["is_completed"]) == (None, None, True)
    assert (rows[1]["customer"], rows[1]["source_document"]) == ({"name": "Kund AB"}, {"file_name": "avtal.pdf"})

  async def test_the_overdue_invoices_are_the_owed_ones_past_their_due_date(
    self, client: httpx.AsyncClient, db: Database, user: User, company: UUID, clock: Clock
  ) -> None:
    customer = await db.customer(company)
    number = 0

    async def invoice(in_company: UUID = company, **values: Any) -> str:
      nonlocal number
      number += 1
      row = {"user_id": user.id, "customer_id": customer, "invoice_number": f"F{number}", "invoice_date": "2026-10-01", "due_date": "2026-11-16"}
      row |= {
        "status": "sent",
        "document_type": "invoice",
        "currency": "SEK",
        "subtotal": 100,
        "vat_amount": 25,
        "total": 125,
        "total_sek": None,
        "remaining_amount": 125,
      }
      return await db.insert("invoices", company_id=in_company, **{**row, **values})

    await invoice()
    original = await invoice(status="partially_paid", remaining_amount=40.5, due_date="2026-11-01")
    await invoice(status="overdue", currency="EUR", total_sek=1400, due_date="2026-11-02")
    # Not overdue: due today, paid, a draft, a proforma, nothing left, a credit note by its link and by its sign.
    await invoice(due_date="2026-11-17")
    await invoice(status="paid", remaining_amount=0)
    await invoice(status="draft")
    await invoice(document_type="proforma")
    settled = await invoice()
    await db.session.execute(text("UPDATE invoices SET remaining_amount = 0 WHERE id = CAST(:id AS uuid)"), {"id": settled})
    await invoice(credited_invoice_id=original)
    await invoice(total=-125)
    await invoice(await make_company(db.session, user, name="Annat AB", active=False))

    invoices = (await client.get("/deadlines/page")).json()["data"]["overdue_invoices"]
    assert sorted(invoices, key=lambda row: row["due_date"]) == [
      {"due_date": "2026-11-01", "total": 125, "total_sek": None, "remaining_amount": 40.5, "currency": "SEK"},
      {"due_date": "2026-11-02", "total": 125, "total_sek": 1400, "remaining_amount": 125, "currency": "EUR"},
      {"due_date": "2026-11-16", "total": 125, "total_sek": None, "remaining_amount": 125, "currency": "SEK"},
    ]

  @pytest.mark.parametrize("table", ["FROM deadlines d", "FROM invoices"])
  async def test_either_read_failing_fails_the_page(
    self, client: httpx.AsyncClient, company: UUID, broken_statement: Callable[[str], None], table: str
  ) -> None:
    broken_statement(table)
    assert (await client.get("/deadlines/page")).status_code == 500

  async def test_needs_a_sign_in(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/deadlines/page")).status_code == 401


class TestPut:
  async def test_returns_400_for_an_invalid_due_date(self, client: httpx.AsyncClient, db: Database, company: UUID) -> None:
    deadline = await db.deadline(company)
    response = await client.put(f"/deadlines/{deadline}", json={"due_date": "not-a-date"})
    assert (response.status_code, response.json()["type"]) == (400, "validation_error")

  async def test_returns_400_when_nothing_is_updated(self, client: httpx.AsyncClient, db: Database, company: UUID) -> None:
    response = await client.put(f"/deadlines/{await db.deadline(company)}", json={})
    assert (response.status_code, response.json()) == (400, {"error": "Nothing to update"})

  async def test_returns_404_when_the_deadline_does_not_exist_in_the_company(self, client: httpx.AsyncClient, db: Database, user: User, company: UUID) -> None:
    foreign = await db.deadline(await make_company(db.session, user, name="Annat AB", active=False))
    for deadline in (foreign, UNKNOWN_ID):
      assert (await client.put(f"/deadlines/{deadline}", json={"title": "Ny"})).status_code == 404
    row = await db.one("deadlines", foreign)
    assert row is not None and row["title"] == "Möte med revisorn"

  async def test_updates_the_named_fields_only(self, client: httpx.AsyncClient, db: Database, company: UUID) -> None:
    deadline = await db.deadline(company, notes="ta med pärmen")
    response = await client.put(f"/deadlines/{deadline}", json={"title": "Nytt namn", "due_time": "09:30"})
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["title"], data["due_time"], data["notes"], data["due_date"]) == ("Nytt namn", "09:30:00", "ta med pärmen", "2026-12-01")


class TestDelete:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "DELETE", f"/deadlines/{UNKNOWN_ID}")).status_code == 401

  async def test_returns_404_when_the_deadline_does_not_exist(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.delete(f"/deadlines/{UNKNOWN_ID}")).status_code == 404

  async def test_the_404_is_the_canonical_envelope_with_the_swedish_message(self, client: httpx.AsyncClient, company: UUID) -> None:
    error = (await client.delete(f"/deadlines/{UNKNOWN_ID}")).json()["error"]
    assert (error["code"], error["message"]) == ("DEADLINE_NOT_FOUND", "Deadline hittades inte.")

  async def test_hard_deletes_a_user_created_deadline(self, client: httpx.AsyncClient, db: Database, company: UUID) -> None:
    deadline = await db.deadline(company)
    response = await client.delete(f"/deadlines/{deadline}")
    assert (response.status_code, response.json()) == (200, {"success": True})
    assert await db.one("deadlines", deadline) is None

  async def test_dismisses_a_system_deadline_instead_of_deleting_it(self, client: httpx.AsyncClient, db: Database, company: UUID) -> None:
    deadline = await db.system_deadline(company, "moms_monthly", "2026-10", "2026-12-14")
    response = await client.delete(f"/deadlines/{deadline}")
    assert (response.status_code, response.json()) == (200, {"success": True, "dismissed": True})
    row = await db.one("deadlines", deadline)
    assert row is not None and row["dismissed_at"] is not None

  async def test_returns_404_when_the_row_vanished_before_the_dismissal(
    self, client: httpx.AsyncClient, db: Database, company: UUID, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    deadline = await db.system_deadline(company, "moms_monthly", "2026-10", "2026-12-14")
    execute = session.execute

    async def racing(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "SET dismissed_at" in str(statement):
        await execute(text("DELETE FROM deadlines WHERE id = CAST(:id AS uuid)"), {"id": deadline})
      return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", racing)
    assert (await client.delete(f"/deadlines/{deadline}")).status_code == 404


class TestComplete:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", f"/deadlines/{UNKNOWN_ID}/complete")).status_code == 401

  async def test_returns_403_for_a_viewer_and_leaves_the_row(self, client: httpx.AsyncClient, db: Database, user: User) -> None:
    company = await make_company(db.session, user, role="viewer")
    deadline = await db.deadline(company)
    assert (await client.post(f"/deadlines/{deadline}/complete", json={"is_completed": True})).status_code == 403
    row = await db.one("deadlines", deadline)
    assert row is not None and not row["is_completed"]

  @pytest.mark.parametrize("deadline_id", [UNKNOWN_ID, "deadline-1"])
  async def test_returns_404_with_the_swedish_message(self, client: httpx.AsyncClient, company: UUID, deadline_id: str) -> None:
    response = await client.post(f"/deadlines/{deadline_id}/complete", json={"is_completed": True})
    error = response.json()["error"]
    assert (response.status_code, error["code"], error["message"]) == (404, "DEADLINE_NOT_FOUND", "Deadline hittades inte.")

  async def test_marks_a_deadline_complete_and_undoes_it_each_time_to_the_named_state(self, client: httpx.AsyncClient, db: Database, company: UUID) -> None:
    deadline = await db.deadline(company)
    for state in (True, False, False):
      response = await client.post(f"/deadlines/{deadline}/complete", json={"is_completed": state})
      data = response.json()["data"]
      assert (response.status_code, data["is_completed"], data["completed_at"] is not None) == (200, state, state)

  async def test_completing_twice_keeps_the_first_completed_at(self, client: httpx.AsyncClient, db: Database, company: UUID) -> None:
    deadline = await db.deadline(company, is_completed=True, completed_at=FILED_AT)
    assert (await client.post(f"/deadlines/{deadline}/complete", json={"is_completed": True})).status_code == 200
    row = await db.one("deadlines", deadline)
    assert row is not None and row["completed_at"] == utc(FILED_AT)

  @pytest.mark.parametrize("content", ["", "  ", "{}"])
  async def test_toggles_without_a_named_state(self, client: httpx.AsyncClient, db: Database, company: UUID, content: str) -> None:
    deadline = await db.deadline(company)
    states = [(await client.post(f"/deadlines/{deadline}/complete", content=content)).json()["data"]["is_completed"] for _ in range(2)]
    assert states == [True, False]

  @pytest.mark.parametrize(
    "content", ['{"is_completed": "false"}', '{"is_completed": 1}', '{"is_completed": null}', '{"completed": true}', "[]", "{is_completed"]
  )
  async def test_a_malformed_body_is_400_and_never_a_toggle(self, client: httpx.AsyncClient, db: Database, company: UUID, content: str) -> None:
    deadline = await db.deadline(company)
    assert (await client.post(f"/deadlines/{deadline}/complete", content=content)).status_code == 400
    row = await db.one("deadlines", deadline)
    assert row is not None and not row["is_completed"]


class TestGenerate:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/tax-deadlines/generate")).status_code == 401

  async def test_returns_403_for_a_viewer(self, client: httpx.AsyncClient, db: Database, user: User) -> None:
    company = await make_company(db.session, user, role="viewer")
    await db.settings(company)
    assert (await client.post("/tax-deadlines/generate")).status_code == 403
    assert await db.rows("deadlines", company) == []

  async def test_returns_404_without_company_settings(self, client: httpx.AsyncClient, db: Database, company: UUID) -> None:
    await db.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    response = await client.post("/tax-deadlines/generate")
    assert (response.status_code, response.json()) == (404, {"error": "Company settings not found"})

  async def test_regenerates_the_companys_deadlines(self, client: httpx.AsyncClient, db: Database, company: UUID, clock: Clock) -> None:
    await db.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    await db.settings(company, f_skatt=True, vat_registered=True, moms_period="monthly", fiscal_year_start_month=1)
    first = (await client.post("/tax-deadlines/generate")).json()
    generated = await db.deadlines(company)
    assert first == {"success": True, "created": len(generated), "deleted": 0}
    assert generated["moms_monthly:2026-10"] == "2026-12-14"
    assert (await client.post("/tax-deadlines/generate")).json() == {"success": True, "created": len(generated), "deleted": len(generated)}
    assert await db.deadlines(company) == generated

  async def test_returns_500_when_the_generation_fails(
    self, client: httpx.AsyncClient, db: Database, company: UUID, broken_statement: Callable[[str], None]
  ) -> None:
    await db.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
    await db.settings(company, f_skatt=True)
    broken_statement("INSERT INTO deadlines")
    response = await client.post("/tax-deadlines/generate")
    assert (response.status_code, response.json()) == (500, {"error": "Failed to generate tax deadlines"})
