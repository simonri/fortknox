"""Ports of src/app/api/calendar/feed/__tests__/route.test.ts and calendar/feed/[token]/__tests__/route.test.ts."""

import re
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.models.user import User
from api.settings import Environment, settings
from api.tax import calendar_feed_endpoints
from api.tests.bookkeeping.conftest import anonymous
from api.tests.tax.conftest import Clock, Database
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

URL = "/calendar/feed"


class TestTheCompanysFeed:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    for method in ("GET", "POST", "PUT", "DELETE"):
      assert (await anonymous(app, method, URL)).status_code == 401

  async def test_there_is_none_until_it_is_created(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.get(URL)).json() == {"data": None}

  async def test_creating_mints_a_token_and_answers_both_links(self, client: httpx.AsyncClient, db: Database, user: User, company: UUID) -> None:
    response = await client.post(URL)
    assert response.status_code == 200
    feed = response.json()["data"]
    assert UUID(feed["feed_token"]) and (feed["user_id"], feed["company_id"]) == (str(user.id), str(company))
    assert (feed["is_active"], feed["include_tax_deadlines"], feed["include_invoices"]) == (True, True, True)
    assert feed["httpsUrl"] == f"{settings.API_BASE_URL}/calendar/feed/{feed['feed_token']}"
    assert feed["webcalUrl"] == re.sub(r"^https?", "webcal", feed["httpsUrl"])
    assert (await client.get(URL)).json()["data"] == feed

  async def test_production_never_answers_a_link_on_the_default_base_url(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    token = (await client.post(URL)).json()["data"]["feed_token"]
    production = settings.model_copy(update={"ENV": Environment.production})
    production.model_fields_set.discard("API_BASE_URL")
    monkeypatch.setattr(calendar_feed_endpoints, "settings", production)
    for method, body in (("GET", None), ("PUT", {"include_invoices": False}), ("DELETE", None)):
      response = await client.request(method, URL, json=body)
      assert response.status_code == 500
      assert token not in response.text and "webcalUrl" not in response.text

    production.API_BASE_URL = "https://api.example.se"
    feed = (await client.get(URL)).json()["data"]
    assert feed["httpsUrl"] == f"https://api.example.se/calendar/feed/{feed['feed_token']}"
    assert feed["webcalUrl"] == f"webcal://api.example.se/calendar/feed/{feed['feed_token']}"

  async def test_production_does_not_create_a_feed_without_a_base_url(self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
    production = settings.model_copy(update={"ENV": Environment.production, "API_BASE_URL": ""})
    monkeypatch.setattr(calendar_feed_endpoints, "settings", production)
    response = await client.post(URL)
    assert response.status_code == 500 and "webcalUrl" not in response.text

  async def test_a_second_feed_is_409(self, client: httpx.AsyncClient, db: Database, company: UUID) -> None:
    await client.post(URL)
    response = await client.post(URL)
    assert (response.status_code, response.json()) == (409, {"error": "Calendar feed already exists"})
    assert len(await db.rows("calendar_feeds", company)) == 1

  async def test_only_the_two_toggles_can_be_set(self, client: httpx.AsyncClient, company: UUID) -> None:
    token = (await client.post(URL)).json()["data"]["feed_token"]
    for body in ({"feed_token": str(uuid4())}, {"include_invoices": True, "expires_at": None}, {}):
      assert (await client.put(URL, json=body)).status_code == 400
    response = await client.put(URL, json={"include_invoices": False})
    feed = response.json()["data"]
    assert (response.status_code, feed["include_invoices"], feed["include_tax_deadlines"], feed["feed_token"]) == (200, False, True, token)

  async def test_rotating_replaces_the_token_and_resets_the_counters(self, client: httpx.AsyncClient, db: Database, company: UUID) -> None:
    token = (await client.post(URL)).json()["data"]["feed_token"]
    await db.session.execute(text("UPDATE calendar_feeds SET access_count = 7, last_accessed_at = now() WHERE company_id = :c"), {"c": company})
    feed = (await client.delete(URL)).json()["data"]
    assert feed["feed_token"] != token
    assert (feed["access_count"], feed["last_accessed_at"]) == (0, None)
    assert (await client.get(f"{URL}/{token}")).status_code == 404

  async def test_a_viewer_reads_but_cannot_write(self, client: httpx.AsyncClient, db: Database, user: User) -> None:
    await make_company(db.session, user, role="viewer")
    assert (await client.get(URL)).status_code == 200
    for method in ("POST", "PUT", "DELETE"):
      assert (await client.request(method, URL, json={"include_invoices": True})).status_code == 403


class PublicFeed:
  def __init__(self, app: FastAPI, db: Database, company: UUID) -> None:
    self.app, self.db, self.company = app, db, company
    self.token = str(uuid4())

  async def get(self, token: str | None = None) -> httpx.Response:
    return await anonymous(self.app, "GET", f"{URL}/{token or self.token}")

  async def sql(self, statement: str) -> None:
    await self.db.session.execute(text(statement), {"c": self.company})

  async def invoice(self, number: str, due_date: str = "2026-12-01", **values: Any) -> str:
    row = {"customer_id": self.customer, "invoice_number": number, "invoice_date": "2026-01-01", "due_date": due_date, "status": "sent"}
    amounts = {"currency": "SEK", "subtotal": 1000, "vat_amount": 250, "total": 1250, "document_type": "invoice"}
    return await self.db.insert("invoices", company_id=self.company, user_id=self.db.user.id, **{**row, **amounts, **values})

  customer: str


@pytest_asyncio.fixture
async def public(app: FastAPI, client: httpx.AsyncClient, db: Database, user: User, company: UUID, clock: Clock) -> PublicFeed:
  feed = PublicFeed(app, db, company)
  feed.customer = await db.customer(company)
  toggles = {"is_active": True, "include_tax_deadlines": True, "include_invoices": True, "access_count": 0}
  await db.insert("calendar_feeds", company_id=company, user_id=user.id, feed_token=feed.token, **toggles)
  return feed


class TestThePublicFeed:
  async def test_returns_400_for_a_token_that_is_not_a_uuid(self, public: PublicFeed) -> None:
    assert (await public.get("not-a-uuid")).status_code == 400

  async def test_returns_404_when_no_active_feed_has_the_token(self, public: PublicFeed) -> None:
    assert (await public.get(str(uuid4()))).status_code == 404
    await public.sql("UPDATE calendar_feeds SET is_active = false WHERE company_id = :c")
    assert (await public.get()).status_code == 404

  async def test_returns_410_once_expired(self, public: PublicFeed) -> None:
    await public.sql("UPDATE calendar_feeds SET expires_at = now() - interval '1 day' WHERE company_id = :c")
    assert (await public.get()).status_code == 410

  async def test_stops_when_the_creator_is_no_longer_a_member(self, public: PublicFeed) -> None:
    await public.sql("DELETE FROM company_members WHERE company_id = :c")
    response = await public.get()
    assert (response.status_code, response.text) == (404, "Feed not found or inactive")

  async def test_stops_when_the_company_is_archived(self, public: PublicFeed) -> None:
    await public.sql("UPDATE companies SET archived_at = now() WHERE id = :c")
    assert (await public.get()).status_code == 404

  async def test_returns_500_when_the_membership_cannot_be_read(self, public: PublicFeed, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unreadable(*_args: Any) -> None:
      raise RuntimeError("connection reset")

    monkeypatch.setattr(calendar_feed_endpoints, "read_live_membership", unreadable)
    assert (await public.get()).status_code == 500

  async def test_serves_the_companys_calendar_while_the_creator_is_a_member(self, public: PublicFeed, user: User) -> None:
    db, company = public.db, public.company
    await db.system_deadline(company, "moms_monthly", "2026-10", "2026-12-14")
    await db.deadline(company)
    await db.deadline(company, title="Bortvald", dismissed_at="2026-11-01T00:00:00Z")
    await db.deadline(await make_company(db.session, user, name="Annat AB", active=False), title="Annat bolag")
    await public.invoice("1001")
    response = await public.get()
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/calendar; charset=utf-8"
    assert "fortknox.ics" in response.headers["content-disposition"]
    assert "no-store" in response.headers["cache-control"]
    ics = response.text.replace("\r\n\t", "").replace("\r\n ", "")
    assert ics.startswith("BEGIN:VCALENDAR")
    for present in ("moms_monthly 2026-10", "Möte med revisorn", "1001", "Kund AB"):
      assert present in ics
    for absent in ("Bortvald", "Annat bolag"):
      assert absent not in ics
    [row] = await db.rows("calendar_feeds", company)
    assert row["access_count"] == 1 and row["last_accessed_at"] is not None

  async def test_the_toggles_hide_system_deadlines_and_invoices(self, public: PublicFeed) -> None:
    await public.db.system_deadline(public.company, "moms_monthly", "2026-10", "2026-12-14")
    await public.db.deadline(public.company)
    await public.invoice("1001")
    await public.sql("UPDATE calendar_feeds SET include_tax_deadlines = false, include_invoices = false WHERE company_id = :c")
    ics = (await public.get()).text
    assert "Möte med revisorn" in ics
    assert "moms_monthly" not in ics and "Kund AB" not in ics

  async def test_an_invoice_is_only_there_while_it_can_be_owed(self, public: PublicFeed) -> None:
    original = await public.invoice("F-1001")
    await public.invoice("F-1002", status="paid")
    await public.invoice("F-9001", credited_invoice_id=original, subtotal=-1000, vat_amount=-250, total=-1250)
    await public.invoice("F-9002", document_type="proforma")
    await public.invoice("F-9003", status="draft")
    ics = (await public.get()).text
    assert [number for number in ("F-1001", "F-1002", "F-9001", "F-9002", "F-9003") if number in ics] == ["F-1001", "F-1002"]

  @pytest.mark.parametrize(
    ("instant", "first", "last", "before", "after"),
    [
      ("2026-07-01T23:30:00Z", "2026-04-02", "2027-07-02", "2026-04-01", "2027-07-03"),
      ("2026-01-15T23:30:00Z", "2025-10-16", "2027-01-16", "2025-10-15", "2027-01-17"),
    ],
    ids=["summer", "winter"],
  )
  async def test_the_window_runs_from_the_swedish_calendar_day(
    self, public: PublicFeed, clock: Clock, instant: str, first: str, last: str, before: str, after: str
  ) -> None:
    clock.at(instant)
    for name, day in {"first": first, "last": last, "before": before, "after": after}.items():
      await public.db.deadline(public.company, title=f"deadline-{name}", due_date=day)
      await public.invoice(f"invoice-{name}", day)
    ics = (await public.get()).text
    for kind in ("deadline", "invoice"):
      assert [name for name in ("first", "last", "before", "after") if f"{kind}-{name}" in ics] == ["first", "last"]

  async def test_a_token_gets_sixty_requests_a_minute(self, public: PublicFeed) -> None:
    token = str(uuid4())
    statuses = [(await public.get(token)).status_code for _ in range(61)]
    assert (set(statuses[:60]), statuses[60]) == ({404}, 429)
