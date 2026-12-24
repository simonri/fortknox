"""Port of src/app/api/tax-assessment-notices/__tests__/route.test.ts, on real rows: the kvarskatt deadline the
regeneration writes is asserted too."""

from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.bookkeeping.conftest import anonymous
from api.tests.tax.conftest import Clock, Database
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

UNKNOWN_ID = "6f1c0a52-3b7e-4c1d-9a8e-2b4d5e6f7a80"
URL = "/tax-assessment-notices"


@pytest_asyncio.fixture
async def period(db: Database, company: UUID, clock: Clock) -> str:
  await db.session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})
  await db.settings(company, fiscal_year_start_month=1)
  return await db.fiscal_period(company, "2025-01-01", "2025-12-31", name="2025")


def notice(period: str, **over: Any) -> dict[str, Any]:
  return {"fiscal_period_id": period, "decision_type": "final", "decision_date": "2026-11-10", "payment_due_date": "2027-02-12", **over}


async def kvarskatt(db: Database, company: UUID) -> list[tuple[Any, ...]]:
  rows = await db.rows("deadlines", company, "title, due_date::text AS due, tax_assessment_notice_id::text AS notice, dismissed_at, is_completed")
  return [(r["title"], r["due"], r["notice"], r["dismissed_at"] is not None) for r in rows if r["notice"]]


class TestTheNotices:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    for method, url in (("GET", URL), ("POST", URL), ("PATCH", f"{URL}/{UNKNOWN_ID}")):
      assert (await anonymous(app, method, url)).status_code == 401

  async def test_a_viewer_cannot_write(self, client: httpx.AsyncClient, db: Database, user: User) -> None:
    await make_company(db.session, user, role="viewer")
    assert (await client.post(URL, json=notice(UNKNOWN_ID))).status_code == 403

  async def test_records_a_notice_generates_its_deadline_and_lists_the_active_ones(
    self, client: httpx.AsyncClient, db: Database, company: UUID, period: str
  ) -> None:
    response = await client.post(URL, json=notice(period))
    assert response.status_code == 201
    data = response.json()["data"]
    assert (data["fiscal_period"]["name"], data["decision_date"], data["payment_due_date"]) == ("2025", "2026-11-10", "2027-02-12")
    assert await kvarskatt(db, company) == [("Kvarskatt slutskattebesked, 2025", "2027-02-12", data["id"], False)]
    listed = (await client.get(URL)).json()["data"]
    assert [row["id"] for row in listed] == [data["id"]]

  async def test_recording_the_same_decision_again_updates_it_and_its_deadline(
    self, client: httpx.AsyncClient, db: Database, company: UUID, period: str
  ) -> None:
    first = (await client.post(URL, json=notice(period))).json()["data"]
    again = (await client.post(URL, json=notice(period, payment_due_date="2027-03-12"))).json()["data"]
    assert (again["id"], again["payment_due_date"]) == (first["id"], "2027-03-12")
    assert await kvarskatt(db, company) == [("Kvarskatt slutskattebesked, 2025", "2027-03-12", first["id"], False)]

  async def test_returns_400_for_a_due_date_before_the_decision(self, client: httpx.AsyncClient, db: Database, company: UUID, period: str) -> None:
    response = await client.post(URL, json=notice(period, payment_due_date="2026-11-01"))
    assert (response.status_code, response.json()["errors"][0]["field"]) == (400, "payment_due_date")
    assert await db.rows("tax_assessment_notices", company) == []

  async def test_returns_404_for_a_fiscal_period_of_another_company(
    self, client: httpx.AsyncClient, db: Database, user: User, company: UUID, period: str
  ) -> None:
    other = await make_company(db.session, user, name="Annat AB", active=False)
    foreign = await db.fiscal_period(other, "2025-01-01", "2025-12-31")
    response = await client.post(URL, json=notice(foreign))
    assert (response.status_code, response.json()["error"]["code"]) == (404, "FISCAL_PERIOD_NOT_FOUND")
    own = (await client.post(URL, json=notice(period))).json()["data"]
    assert (await client.patch(f"{URL}/{own['id']}", json={"fiscal_period_id": foreign})).status_code == 404

  async def test_a_notice_outside_the_company_cannot_be_changed(self, client: httpx.AsyncClient, db: Database, user: User, company: UUID, period: str) -> None:
    other = await make_company(db.session, user, name="Annat AB", active=False)
    foreign_period = await db.fiscal_period(other, "2025-01-01", "2025-12-31")
    foreign = await db.insert("tax_assessment_notices", company_id=other, user_id=user.id, **notice(foreign_period))
    for notice_id in (foreign, UNKNOWN_ID):
      assert (await client.patch(f"{URL}/{notice_id}", json={"archived": True})).status_code == 404
    row = await db.one("tax_assessment_notices", foreign)
    assert row is not None and row["archived_at"] is None
    assert (await client.get(URL)).json() == {"data": []}

  async def test_moves_the_deadline_with_the_notice_and_checks_the_merged_dates(
    self, client: httpx.AsyncClient, db: Database, company: UUID, period: str
  ) -> None:
    own = (await client.post(URL, json=notice(period))).json()["data"]
    refused = await client.patch(f"{URL}/{own['id']}", json={"payment_due_date": "2026-11-01"})
    assert (refused.status_code, refused.json()["errors"][0]["field"]) == (400, "payment_due_date")
    moved = await client.patch(f"{URL}/{own['id']}", json={"payment_due_date": "2027-03-12", "decision_type": "reassessment"})
    assert moved.status_code == 200
    assert await kvarskatt(db, company) == [("Kvarskatt omprövning, 2025", "2027-03-12", own["id"], False)]

  async def test_archiving_dismisses_the_pending_deadline_and_restoring_brings_it_back(
    self, client: httpx.AsyncClient, db: Database, company: UUID, period: str
  ) -> None:
    own = (await client.post(URL, json=notice(period))).json()["data"]
    assert (await client.patch(f"{URL}/{own['id']}", json={"archived": True})).json()["data"]["archived_at"]
    assert [row[3] for row in await kvarskatt(db, company)] == [True]
    assert (await client.get(URL)).json() == {"data": []}
    assert (await client.patch(f"{URL}/{own['id']}", json={"archived": False})).json()["data"]["archived_at"] is None
    assert [row[3] for row in await kvarskatt(db, company)] == [False]
