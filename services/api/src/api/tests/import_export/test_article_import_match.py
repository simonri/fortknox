"""POST /import/articles/match (port of src/app/api/import/articles/__tests__/match.test.ts, 5 cases)."""

from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.tests.parties.conftest import anonymous, insert_article
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

URL = "/import/articles/match"
KEY = {"article_number": "A-1", "name": "Skruv"}


@pytest.mark.asyncio
class TestMatchArticles:
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", URL, json={"rows": [KEY]})).status_code == 401

  async def test_refuses_an_empty_key_list(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(URL, json={"rows": []})).status_code == 400

  async def test_refuses_more_than_the_per_call_ceiling_so_the_client_batches(self, client: httpx.AsyncClient, company: UUID) -> None:
    rows = [{"article_number": f"N-{i}", "name": "x"} for i in range(20_001)]
    assert (await client.post(URL, json={"rows": rows})).status_code == 400
    assert (await client.post(URL, json={"rows": rows[:-1]})).status_code == 200

  async def test_answers_one_match_or_null_per_key_in_order_number_first_then_name(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    by_number = await insert_article(session, company, user.id, name="Skruv M6", article_number="A-1")
    by_name = await insert_article(session, company, user.id, name="Konsulttimme")
    rows = [
      {"article_number": "A-1", "name": "Annat namn"},
      {"article_number": None, "name": "  KONSULTTIMME "},
      {"article_number": "A-404", "name": "Ny artikel"},
    ]

    response = await client.post(URL, json={"rows": rows})

    assert response.status_code == 200
    assert response.json()["data"] == {
      "duplicate_count": 2,
      "matches": [
        {"article_id": str(by_number), "matched_by": "article_number", "existing_name": "Skruv M6"},
        {"article_id": str(by_name), "matched_by": "name", "existing_name": "Konsulttimme"},
        None,
      ],
    }

  async def test_answers_500_when_the_article_read_fails(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("ALTER TABLE articles RENAME TO articles_hidden"))
    response = await client.post(URL, json={"rows": [KEY]})
    assert (response.status_code, response.json()["error"]["code"]) == (500, "REG_IMPORT_PARSE_FAILED")
