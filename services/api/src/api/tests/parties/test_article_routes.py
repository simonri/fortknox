"""Ports of the article route tests:

- src/app/api/articles/__tests__/route.test.ts (8: GET/POST /articles)
- src/app/api/articles/__tests__/id.test.ts (10: GET/PATCH/DELETE /articles/{id})

The routes run against the migrated database: a queued chart row or article is inserted, and the queued
PGRST116 is a row that is not there.
"""

from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.articles import commands as article_commands
from api.articles import endpoints as article_endpoints
from api.events.bus import event_bus
from api.models.user import User
from api.tests.ledger.conftest import insert_account
from api.tests.parties.conftest import anonymous, insert_article, insert_customer, insert_row, row
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  events: list[dict[str, Any]] = []
  original = event_bus.emit

  async def emit(evt: Any, *, session: Any) -> None:
    events.append({"type": evt.type, "payload": evt.payload.to_wire()})
    await original(evt, session=session)

  monkeypatch.setattr(event_bus, "emit", emit)
  return events


@pytest.mark.asyncio
class TestListAndCreate:
  async def test_get_lists_the_company_articles(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_article(session, company, user.id, name="Konsulttimme")
    await insert_article(session, company, user.id, name="Licens")
    res = await client.get("/articles")
    assert res.status_code == 200
    assert [a["name"] for a in res.json()["data"]] == ["Konsulttimme", "Licens"]

  async def test_post_rejects_an_invalid_body_missing_name_with_400(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/articles", json={"price_excl_vat": 100})
    assert res.status_code == 400

  async def test_post_rejects_a_3xxx_revenue_account_unknown_to_chart_and_bas(self, client: httpx.AsyncClient, company: UUID) -> None:
    # 3041 is not a BAS 2026 account and has no chart row.
    res = await client.post("/articles", json={"name": "Frakt", "price_excl_vat": 100, "revenue_account": "3041"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ARTICLE_REVENUE_ACCOUNT_INVALID"

  async def test_post_answers_accounts_not_in_chart_for_a_bas_class_3_account_missing_from_the_chart(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.post("/articles", json={"name": "Frakt", "price_excl_vat": 100, "revenue_account": "3999"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ACCOUNTS_NOT_IN_CHART"
    assert res.json()["error"]["account_numbers"] == ["3999"]

  async def test_post_answers_accounts_not_in_chart_for_an_inactive_class_3_chart_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "3001", is_active=False)
    res = await client.post("/articles", json={"name": "Frakt", "price_excl_vat": 100, "revenue_account": "3001"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ACCOUNTS_NOT_IN_CHART"

  async def test_post_accepts_a_revenue_account_that_is_active_class_3_in_the_chart(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "3001")
    res = await client.post("/articles", json={"name": "Frakt", "price_excl_vat": 100, "revenue_account": "3001"})
    assert res.status_code == 200
    assert res.json()["data"]["revenue_account"] == "3001"

  async def test_post_accepts_a_posting_account_that_is_active_class_2_in_the_chart(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_account(session, company, user.id, "2897")
    res = await client.post("/articles", json={"name": "Deposition", "price_excl_vat": 1000, "vat_rate": 0, "revenue_account": "2897"})
    assert res.status_code == 200
    assert res.json()["data"]["revenue_account"] == "2897"

  async def test_post_creates_an_article_and_auto_assigns_a_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, emitted: list[dict[str, Any]]
  ) -> None:
    await session.execute(text("UPDATE company_settings SET next_article_number = 7 WHERE company_id = :c"), {"c": company})
    res = await client.post("/articles", json={"name": "Konsulttimme", "price_excl_vat": 1200, "vat_rate": 25})
    assert res.status_code == 200
    data = res.json()["data"]
    assert data["article_number"] == "7"
    assert (await row(session, "articles", data["id"]))["article_number"] == "7"
    assert [e["type"] for e in emitted] == ["article.created"]
    assert emitted[0]["payload"]["article"]["article_number"] == "7"


@pytest.mark.asyncio
class TestArticleById:
  async def test_get_returns_404_when_the_article_is_not_found(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.get(f"/articles/{uuid4()}")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ARTICLE_NOT_FOUND"

  @pytest.mark.parametrize(("method", "body"), [("GET", None), ("PATCH", {"price_excl_vat": 1500}), ("DELETE", None)])
  async def test_answers_404_for_an_id_that_is_not_a_uuid_before_any_query(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch, method: str, body: dict[str, Any] | None
  ) -> None:
    async def no_query(*_: Any, **__: Any) -> None:
      raise AssertionError("the articles table was read")

    monkeypatch.setattr(article_endpoints, "select_rows", no_query)
    monkeypatch.setattr(article_commands, "update_returning", no_query)
    res = await client.request(method, "/articles/new", json=body)
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ARTICLE_NOT_FOUND"

  async def test_patch_updates_a_field_and_returns_the_row(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    article = await insert_article(session, company, user.id, price_excl_vat=1200)
    res = await client.patch(f"/articles/{article}", json={"price_excl_vat": 1500})
    assert res.status_code == 200
    assert res.json()["data"]["price_excl_vat"] == 1500

  async def test_patch_toggles_active_on_its_own_without_any_other_field(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    article = await insert_article(session, company, user.id)

    # Only the articles update: a body that carries nothing but the flag triggers no revenue-account lookup.
    async def no_lookup(*_: Any) -> None:
      raise AssertionError("revenue-account lookup ran")

    monkeypatch.setattr(article_commands, "check_revenue_account", no_lookup)
    res = await client.patch(f"/articles/{article}", json={"active": False})
    assert res.status_code == 200
    assert res.json()["data"]["active"] is False

  async def test_patch_answers_accounts_not_in_chart_for_a_bas_class_3_account_missing_from_the_chart(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    article = await insert_article(session, company, user.id)
    res = await client.patch(f"/articles/{article}", json={"revenue_account": "3999"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ACCOUNTS_NOT_IN_CHART"
    assert res.json()["error"]["account_numbers"] == ["3999"]

  async def test_patch_rejects_a_3xxx_revenue_account_unknown_to_chart_and_bas(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    article = await insert_article(session, company, user.id)
    res = await client.patch(f"/articles/{article}", json={"revenue_account": "3041"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "ARTICLE_REVENUE_ACCOUNT_INVALID"

  async def test_delete_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "DELETE", f"/articles/{uuid4()}")).status_code == 401

  async def test_delete_returns_404_when_the_article_is_not_found(self, client: httpx.AsyncClient, company: UUID) -> None:
    res = await client.delete(f"/articles/{uuid4()}")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "ARTICLE_NOT_FOUND"

  async def test_delete_rejects_an_article_used_on_an_invoice_line(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    article = await insert_article(session, company, user.id)
    customer = await insert_customer(session, company, user.id)
    invoice = await insert_row(
      session, "invoices", {"user_id": user.id, "company_id": company, "customer_id": customer, "invoice_date": date(2026, 3, 1), "due_date": date(2026, 3, 31)}
    )
    await insert_row(session, "invoice_items", {"invoice_id": invoice, "description": "Konsulttimme", "article_id": article})
    res = await client.delete(f"/articles/{article}")
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ARTICLE_IN_USE"
    assert (await session.execute(text("SELECT count(*) FROM articles WHERE id = :id"), {"id": article})).scalar_one() == 1

  async def test_delete_permanently_removes_an_unused_article(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, emitted: list[dict[str, Any]]
  ) -> None:
    article = await insert_article(session, company, user.id)
    res = await client.delete(f"/articles/{article}")
    assert res.status_code == 200
    assert res.json() == {"success": True}
    assert (await session.execute(text("SELECT count(*) FROM articles WHERE id = :id"), {"id": article})).scalar_one() == 0
    assert emitted == [{"type": "article.deleted", "payload": {"articleId": str(article), "userId": str(user.id), "companyId": str(company)}}]


def test_delete_usage_check_does_not_filter_invoice_items_by_company_id() -> None:
  """invoice_items has no company_id column, so filtering on it made every delete ARTICLE_DELETE_FAILED (a support
  case). Pin the source: tenancy is enforced by the preceding articles lookup."""
  src = (Path(__file__).parents[2] / "articles" / "endpoints.py").read_text()
  usage = src[src.index("FROM invoice_items") :]
  first_query = usage[: usage.index("usage.error")]
  assert "company_id" not in first_query


@pytest.mark.asyncio
async def test_currencies_lists_the_active_reference_rows_by_sort_order(client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
  # Not an Accounted route: ArticleForm read the same rows with the browser Supabase client (parties.web.01).
  await session.execute(text("UPDATE currencies SET active = false WHERE code = 'NOK'"))
  expected = (await session.execute(text("SELECT code, name FROM currencies WHERE active ORDER BY sort_order ASC"))).all()
  res = await client.get("/currencies")
  assert res.status_code == 200
  data = res.json()["data"]
  assert data == [{"code": code, "name": name} for code, name in expected]
  assert data and "NOK" not in [c["code"] for c in data]
