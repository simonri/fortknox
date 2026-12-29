"""POST /import/articles/execute (port of src/app/api/import/articles/__tests__/execute.test.ts). The TS queued the
database's answers; here the import runs on the database, and `statements` counts what it sent."""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.models.user import User
from api.sie.articles import execute
from api.sie.register_runs import diff_updated_rows
from api.tests.ledger.conftest import insert_account
from api.tests.parties.conftest import anonymous, as_viewer, insert_article, insert_row
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

URL = "/import/articles/execute"


def _row(**overrides: Any) -> dict[str, Any]:
  return {
    "row_index": 2,
    "name": "Konsulttimme",
    "name_en": None,
    "article_number": None,
    "type": "tjanst",
    "unit": "tim",
    "price_excl_vat": 950,
    "vat_rate": 25,
    "revenue_account": None,
    "cost_price": None,
    "ean": None,
    "housework_type": None,
    "notes": None,
    **overrides,
  }


async def _import(client: httpx.AsyncClient, *rows: dict[str, Any], update: bool = False) -> dict[str, Any]:
  response = await client.post(URL, json={"rows": list(rows), "update_duplicates": update})
  assert response.status_code == 200, response.text
  return response.json()["data"]


async def _articles(session: AsyncSession, company: UUID) -> dict[str, dict[str, Any]]:
  found = await session.execute(text("SELECT * FROM articles WHERE company_id = :c ORDER BY article_number"), {"c": company})
  return {row["name"]: dict(row) for row in found.mappings()}


async def _runs(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  found = await session.execute(text("SELECT kind, user_id, created_ids, updated_rows FROM register_import_runs WHERE company_id = :c"), {"c": company})
  return [dict(row) for row in found.mappings()]


async def _refuse_article(session: AsyncSession, name: str) -> None:
  """A check violation on writing the article called `name`."""
  await session.execute(
    text(f"""
      CREATE FUNCTION pg_temp.refuse_article() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN IF NEW.name = '{name}' THEN RAISE EXCEPTION 'check violation' USING ERRCODE = '23514'; END IF; RETURN NEW; END $$
    """)
  )
  await session.execute(text("CREATE TRIGGER refuse_article BEFORE INSERT OR UPDATE ON articles FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_article()"))


@pytest.fixture
def statements(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
  """The article writes: (insert | upsert, rows), and (one, 1) or (update, 1) for a row written alone."""
  sent: list[tuple[str, int]] = []
  many, one, update = execute.insert_many_returning, execute.insert_returning, execute.update_returning

  async def spy_many(session: Any, table: str, rows: Any, *, upsert: bool = False) -> Any:
    sent.append(("upsert" if upsert else "insert", len(rows)))
    return await many(session, table, rows, upsert=upsert)

  async def spy_one(*args: Any) -> Any:
    sent.append(("one", 1))
    return await one(*args)

  async def spy_update(*args: Any) -> Any:
    sent.append(("update", 1))
    return await update(*args)

  monkeypatch.setattr(execute, "insert_many_returning", spy_many)
  monkeypatch.setattr(execute, "insert_returning", spy_one)
  monkeypatch.setattr(execute, "update_returning", spy_update)
  return sent


@pytest.fixture
def announced(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  events: list[Any] = []

  async def emit(event: Any, **_kwargs: Any) -> None:
    events.append(event)

  monkeypatch.setattr(execute.event_bus, "emit", emit)
  return events


@pytest.mark.asyncio
class TestExecuteArticles:
  async def test_answers_401_when_unauthenticated(self, app: FastAPI, company: UUID) -> None:
    assert (await anonymous(app, "POST", URL, json={"rows": [_row()], "update_duplicates": False})).status_code == 401

  async def test_refuses_a_viewer(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await as_viewer(session, company, user)
    assert (await client.post(URL, json={"rows": [_row()], "update_duplicates": False})).status_code == 403
    assert await _articles(session, company) == {}

  async def test_answers_400_without_rows(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(URL, json={"rows": [], "update_duplicates": False})).status_code == 400

  async def test_creates_new_articles_in_one_statement_and_announces_them(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, statements: list[tuple[str, int]], announced: list[Any]
  ) -> None:
    await insert_row(session, "company_settings", {"user_id": user.id, "company_id": company, "company_name": "Acme AB", "next_article_number": 7})
    data = await _import(client, _row(), _row(row_index=3, name="Skruv", article_number="A-200", type="vara", price_excl_vat=1.25))

    assert data == {"success": True, "created": 2, "updated": 0, "skipped": 0, "failed": 0, "errors": [], "warnings": [], "notices": []}
    assert statements == [("insert", 2)]
    articles = await _articles(session, company)
    assert articles["Skruv"]["article_number"] == "A-200"
    assert float(articles["Skruv"]["price_excl_vat"]) == 1.25
    # The article without a number was given one.
    assert articles["Konsulttimme"]["article_number"] == "7"
    assert [e.payload.article["article_number"] for e in announced] == ["7", "A-200"]
    assert await _runs(session, company) == [
      {"kind": "articles", "user_id": user.id, "created_ids": [articles["Konsulttimme"]["id"], articles["Skruv"]["id"]], "updated_rows": []}
    ]

  async def test_skips_a_duplicate_by_article_number(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_article(session, company, user.id, name="Existing", article_number="A-1")
    data = await _import(client, _row(article_number="A-1"))
    assert (data["skipped"], data["created"]) == (1, 0)
    assert set(await _articles(session, company)) == {"Existing"}
    assert await _runs(session, company) == []

  async def test_updates_a_duplicate_and_records_what_changed(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    article = await insert_article(session, company, user.id, name="Old", article_number="A-1", price_excl_vat=950, unit="st")
    data = await _import(client, _row(article_number="A-1", name="New name"), update=True)
    assert (data["updated"], data["created"]) == (1, 0)
    # The unit is the parser's default as often as the file's, so it stays.
    assert (await _articles(session, company))["New name"]["unit"] == "st"
    [run] = await _runs(session, company)
    assert run["updated_rows"] == [{"id": str(article), "before": {"name": "Old"}, "after": {"name": "New name"}}]
    assert run["created_ids"] == []

  async def test_matches_a_duplicate_by_name_in_any_case(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_article(session, company, user.id, name="Konsulttimme")
    assert (await _import(client, _row(name="KONSULTTIMME")))["skipped"] == 1

  async def test_a_number_taken_since_the_read_is_a_skip(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, statements: list[tuple[str, int]]
  ) -> None:
    await insert_article(session, company, user.id, name="Existing", article_number="A-DUP")

    async def read_before(*args: Any) -> list[Any]:
      return []

    monkeypatch.setattr(execute, "load_article_keys", read_before)
    data = await _import(client, _row(article_number="A-DUP"))
    assert (data["skipped"], data["failed"], data["created"]) == (1, 0, 0)
    assert statements == [("insert", 1), ("one", 1)]

  async def test_drops_an_inactive_revenue_account_with_one_warning(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_account(session, company, user.id, "3001")
    data = await _import(
      client,
      _row(article_number="A-1", revenue_account="3999"),
      _row(row_index=3, name="Frakt", article_number="A-2", revenue_account="3999"),
      _row(row_index=4, name="Kaffe", article_number="A-3", revenue_account="3001"),
      _row(row_index=5, name="Te", article_number="A-4", revenue_account="5010"),
    )
    assert data["created"] == 4
    assert data["warnings"] == [
      "Försäljningskonto 3999 är inte aktiverat i kontoplanen. Artiklar importerades utan kontoöverstyrning.",
      "Försäljningskonto 5010 är ogiltigt, ignorerades.",
    ]
    assert [(n["code"], n["severity"]) for n in data["notices"]] == [("articles_account_inactive", "action"), ("articles_account_invalid", "notice")]
    articles = await _articles(session, company)
    assert {name: a["revenue_account"] for name, a in articles.items()} == {"Konsulttimme": None, "Frakt": None, "Kaffe": "3001", "Te": None}


@pytest.mark.asyncio
class TestLargeBatches:
  """crm#1383: a supplier price list is written set-based."""

  async def test_writes_1200_new_articles_in_statements_of_at_most_500(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    company: UUID,
    statements: list[tuple[str, int]],
    monkeypatch: pytest.MonkeyPatch,
    announced: list[Any],
  ) -> None:
    async def not_needed(*args: Any) -> str:
      raise AssertionError("every article has a number")

    monkeypatch.setattr(execute, "ensure_article_number", not_needed)
    data = await _import(client, *[_row(row_index=i + 2, name=f"Artikel {i}", article_number=f"N-{i}") for i in range(1200)])
    assert data["created"] == 1200
    assert statements == [("insert", 500), ("insert", 500), ("insert", 200)]
    assert len(await _articles(session, company)) == 1200

  async def test_finds_the_failing_row_by_writing_the_slice_row_by_row(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, statements: list[tuple[str, int]]
  ) -> None:
    await _refuse_article(session, "Trasig")
    data = await _import(client, _row(name="Bra", article_number="A-1"), _row(row_index=3, name="Trasig", article_number="A-2"))
    assert (data["success"], data["created"], data["failed"]) == (False, 1, 1)
    [error] = data["errors"]
    assert (error["row_index"], error["name"]) == (3, "Trasig")
    assert error["reason"]
    assert statements == [("insert", 2), ("one", 1), ("one", 1)]
    assert set(await _articles(session, company)) == {"Bra"}

  async def test_folds_a_later_row_into_the_insert_of_the_article_it_names(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, statements: list[tuple[str, int]]
  ) -> None:
    data = await _import(
      client,
      _row(name="Skruv", article_number="A-1", price_excl_vat=10),
      _row(row_index=3, name="Skruv", article_number="A-1", price_excl_vat=12),
      update=True,
    )
    assert (data["created"], data["updated"]) == (1, 1)
    assert statements == [("insert", 1)]
    assert (await _articles(session, company))["Skruv"]["price_excl_vat"] == 12

  async def test_updates_an_article_two_rows_name_once_with_the_later_values(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, statements: list[tuple[str, int]]
  ) -> None:
    await insert_article(session, company, user.id, name="Skruv", article_number="A-1", price_excl_vat=5)
    data = await _import(
      client,
      _row(name="Skruv", article_number="A-1", price_excl_vat=10, notes="M6"),
      _row(row_index=3, name="Skruv", article_number="A-1", price_excl_vat=12),
      update=True,
    )
    assert data["updated"] == 2
    assert statements == [("upsert", 1)]
    article = (await _articles(session, company))["Skruv"]
    assert (article["price_excl_vat"], article["notes"]) == (12, "M6")

  async def test_updates_existing_articles_in_one_upsert(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, statements: list[tuple[str, int]]
  ) -> None:
    x = await insert_article(session, company, user.id, name="Skruv", article_number="A-1", price_excl_vat=5)
    y = await insert_article(session, company, user.id, name="Mutter", article_number="A-2", price_excl_vat=5)
    data = await _import(
      client,
      _row(name="Skruv", article_number="A-1", price_excl_vat=10),
      _row(row_index=3, name="Mutter", article_number="A-2", price_excl_vat=20),
      update=True,
    )
    assert (data["updated"], data["failed"]) == (2, 0)
    assert statements == [("upsert", 2)]
    articles = await _articles(session, company)
    assert (articles["Skruv"]["article_number"], articles["Skruv"]["price_excl_vat"], articles["Mutter"]["price_excl_vat"]) == ("A-1", 10, 20)
    [run] = await _runs(session, company)
    assert run["updated_rows"] == [
      {"id": str(x), "before": {"price_excl_vat": 5}, "after": {"price_excl_vat": 10}},
      {"id": str(y), "before": {"price_excl_vat": 5}, "after": {"price_excl_vat": 20}},
    ]

  async def test_reports_the_failing_row_when_the_upsert_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, statements: list[tuple[str, int]]
  ) -> None:
    await insert_article(session, company, user.id, name="Skruv", article_number="A-1", price_excl_vat=5)
    await insert_article(session, company, user.id, name="Mutter", article_number="A-2", price_excl_vat=5)
    await _refuse_article(session, "Mutter")
    data = await _import(
      client,
      _row(name="Skruv", article_number="A-1", price_excl_vat=10),
      _row(row_index=3, name="Mutter", article_number="A-2", price_excl_vat=20),
      update=True,
    )
    assert statements == [("upsert", 2), ("update", 1), ("update", 1)]
    assert (data["updated"], data["failed"]) == (1, 1)
    assert [(e["row_index"], e["name"]) for e in data["errors"]] == [(3, "Mutter")]
    assert {name: a["price_excl_vat"] for name, a in (await _articles(session, company)).items()} == {"Skruv": 10, "Mutter": 5}

  async def test_reads_for_the_undo_only_the_rows_it_updates(
    self, client: httpx.AsyncClient, company: UUID, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await insert_article(session, company, user.id, name="Annan", article_number="A-1")
    named = await insert_article(session, company, user.id, name="Skruv", article_number="A-2")
    read: list[list[str]] = []
    real = execute.snapshot_rows_for_undo

    async def spy(*args: Any, **kwargs: Any) -> Any:
      rows = await real(*args, **kwargs)
      read.append(list(rows))
      return rows

    monkeypatch.setattr(execute, "snapshot_rows_for_undo", spy)
    await _import(client, _row(name="Ny", article_number="A-9"), update=True)
    await _import(client, _row(name="Skruv", article_number="A-2"), update=True)
    assert read == [[], [str(named)]]


@pytest.mark.asyncio
class TestCurrency:
  async def test_imports_a_valid_code_and_sek_where_there_is_none(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    data = await _import(
      client,
      _row(name="EU-tjanst", article_number="A-1", currency="EUR"),
      _row(row_index=3, name="Svensk tjanst", article_number="A-2", currency=None),
    )
    assert (data["created"], data["warnings"]) == (2, [])
    assert {name: a["currency"] for name, a in (await _articles(session, company)).items()} == {"EU-tjanst": "EUR", "Svensk tjanst": "SEK"}

  async def test_drops_an_unknown_code_with_a_warning(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    data = await _import(client, _row(article_number="A-1", currency="XXX"))
    assert data["warnings"] == ["Valutan XXX stöds inte, ignorerades: priset importerades som SEK."]
    assert (await _articles(session, company))["Konsulttimme"]["currency"] == "SEK"

  async def test_an_absent_currency_leaves_the_articles_own(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_article(session, company, user.id, name="Konsulttimme", currency="EUR")
    await _import(client, _row(), update=True)
    assert (await _articles(session, company))["Konsulttimme"]["currency"] == "EUR"

  async def test_refuses_a_malformed_code(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post(URL, json={"rows": [_row(currency="EURO")], "update_duplicates": False})).status_code == 400


def test_the_run_record_leaves_out_what_the_undo_never_restores() -> None:
  before = {"a": {"id": "a", "name": "Gammal", "party_id": None, "updated_at": 1}}
  after = {"id": "a", "name": "Ny", "party_id": "p", "updated_at": 2}
  assert diff_updated_rows(before, set(), [after]) == [{"id": "a", "before": {"name": "Gammal"}, "after": {"name": "Ny"}}]
