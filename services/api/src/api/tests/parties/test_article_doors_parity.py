"""Port of src/app/api/articles/__tests__/article-doors.parity.test.ts: one article, two doors, one row.

The dashboard's POST /articles and PATCH /articles/{id} and the approval of an agent's staged create_article /
update_article share api.articles.commands: the same input must write the same row, and refuse the same way, through
each. The TS compared the two writes the table mock saw; here each door runs against real Postgres and must store the
same expected row. The approval door waits for agent's commit_pending_operation (needs_stub).
"""

import json
from collections.abc import Mapping
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.agent.service import commit_pending_operation
from api.models.user import User
from api.tests.ledger.conftest import insert_account
from api.tests.parties.conftest import insert_article, row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

approval = pytest.mark.needs_stub("api.agent.service.commit_pending_operation")
both_doors = pytest.mark.parametrize("door", ["dashboard", pytest.param("approval", marks=approval)])

# The fields the doors used to store differently: empty texts and a lower-case currency.
CREATE_INPUT = {"name": "Takarbete ", "price_excl_vat": 850, "unit": "tim", "currency": "sek", "notes": "", "ean": "", "housework_type": "bygg"}
UPDATE_INPUT = {"price_excl_vat": 900, "notes": "", "housework_type": ""}


async def approve(session: AsyncSession, company: UUID, user: User, operation_type: str, params: dict[str, Any]) -> dict[str, Any]:
  staged = await session.execute(
    text("""
      INSERT INTO pending_operations (user_id, company_id, operation_type, title, params, risk_level)
      VALUES (:u, :c, :type, 'Artikel', CAST(:params AS jsonb), 'low') RETURNING *
    """),
    {"u": user.id, "c": company, "type": operation_type, "params": json.dumps(params)},
  )
  operation: Mapping[str, Any] = dict(staged.mappings().one())
  return await commit_pending_operation(session, user.id, company, operation, commit_method="user_accept", actor={"type": "user"})


async def article_ids(session: AsyncSession, company: UUID) -> list[UUID]:
  return list((await session.execute(text("SELECT id FROM articles WHERE company_id = :c"), {"c": company})).scalars())


@both_doors
async def test_create_inserts_one_row_from_the_dashboard_and_the_agent_approval(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, door: str
) -> None:
  if door == "dashboard":
    res = await client.post("/articles", json=CREATE_INPUT)
    assert res.status_code == 200, res.text
  else:
    committed = await approve(session, company, user, "create_article", CREATE_INPUT)
    assert committed["status"] == "committed", committed

  [article] = await article_ids(session, company)
  stored = await row(session, "articles", article)
  assert {key: value for key, value in stored.items() if key not in ("id", "created_at", "updated_at")} == {
    "user_id": user.id,
    "company_id": company,
    "article_number": "1",
    "name": "Takarbete",
    "name_en": None,
    "type": "tjanst",
    "unit": "tim",
    "price_excl_vat": 850,
    "vat_rate": 25,
    "currency": "SEK",
    "revenue_account": None,
    "cost_price": None,
    "ean": None,
    "housework_type": "BYGG",
    "notes": None,
    "active": True,
  }


@both_doors
async def test_update_sets_the_same_columns_from_the_dashboard_and_the_agent_approval(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, door: str
) -> None:
  article = await insert_article(session, company, user.id, name="Takarbete", price_excl_vat=850, notes="gammal", ean="123", housework_type="BYGG")
  before = await row(session, "articles", article)

  if door == "dashboard":
    res = await client.patch(f"/articles/{article}", json=UPDATE_INPUT)
    assert res.status_code == 200, res.text
  else:
    committed = await approve(session, company, user, "update_article", {"article_id": str(article), **UPDATE_INPUT})
    assert committed["status"] == "committed", committed

  after = await row(session, "articles", article)
  assert {**after, "updated_at": None} == {**before, "updated_at": None, "price_excl_vat": 900, "notes": None, "housework_type": None}


@both_doors
async def test_both_refuse_a_duplicate_article_number_with_article_duplicate_number(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, door: str
) -> None:
  taken = await insert_article(session, company, user.id, article_number="A-0001")
  body = {**CREATE_INPUT, "article_number": "A-0001"}

  if door == "dashboard":
    res = await client.post("/articles", json=body)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "ARTICLE_DUPLICATE_NUMBER"
  else:
    committed = await approve(session, company, user, "create_article", body)
    assert (committed["status"], committed["code"]) == ("rejected", "ARTICLE_DUPLICATE_NUMBER")
  assert await article_ids(session, company) == [taken]


@both_doors
async def test_both_refuse_a_posting_account_that_is_not_activated_with_accounts_not_in_chart(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, door: str
) -> None:
  await insert_account(session, company, user.id, "3011", is_active=False)
  body = {**CREATE_INPUT, "revenue_account": "3011"}

  if door == "dashboard":
    res = await client.post("/articles", json=body)
    assert res.json()["error"]["code"] == "ACCOUNTS_NOT_IN_CHART"
  else:
    committed = await approve(session, company, user, "create_article", body)
    # Recoverable: the operation stays pending so the approver can activate and retry.
    assert (committed["code"], committed["account_numbers"], committed["operation_status"]) == ("ACCOUNTS_NOT_IN_CHART", ["3011"], "pending")
  assert await article_ids(session, company) == []
