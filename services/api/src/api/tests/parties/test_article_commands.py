"""Port of src/lib/articles/__tests__/article-commands.test.ts: the article register's one rule set
(CreateArticleSchema / UpdateArticleSchema) and its write path (api.articles.commands), shared by the dashboard and
the approval of an agent's staged article. Real Postgres in place of the table mock."""

from typing import Any
from uuid import UUID, uuid4

import pytest
import structlog
from api.articles.commands import create_article, update_article
from api.bookkeeping.fiscal_year_service import OperationContext
from api.common.api_schemas.invoices import CreateArticleSchema, UpdateArticleSchema
from api.common.zod import parse, safe_parse, zod_output
from api.models.user import User
from api.tests.ledger.conftest import insert_account
from api.tests.parties.conftest import insert_article, row
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

BASE = {"name": "EU-konsulting", "price_excl_vat": 950}


def create_input(**fields: Any) -> dict[str, Any]:
  return zod_output(parse(CreateArticleSchema, {**BASE, **fields}))


def update_input(**fields: Any) -> dict[str, Any]:
  return zod_output(parse(UpdateArticleSchema, fields))


@pytest.fixture
def ctx(session: AsyncSession, company: UUID, user: User) -> OperationContext:
  return OperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger("test"))


async def article_count(session: AsyncSession, company: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM articles WHERE company_id = :c"), {"c": company})).scalar_one()


class TestCreateArticleSchema:
  def test_normalizes_a_currency_code_to_upper_case(self) -> None:
    assert create_input(currency="eur")["currency"] == "EUR"

  def test_treats_an_empty_null_or_omitted_currency_as_unset(self) -> None:
    assert create_input(currency="").get("currency") is None
    assert create_input(currency=None).get("currency") is None
    assert create_input().get("currency") is None

  def test_rejects_a_currency_outside_the_supported_set(self) -> None:
    assert not safe_parse(CreateArticleSchema, {**BASE, "currency": "EURO"}).success
    assert not safe_parse(CreateArticleSchema, {**BASE, "currency": "E1"}).success

  def test_trims_the_name_and_refuses_a_blank_one(self) -> None:
    assert create_input(name="  Takarbete ")["name"] == "Takarbete"
    assert not safe_parse(CreateArticleSchema, {**BASE, "name": "   "}).success

  def test_treats_an_empty_unit_as_unset(self) -> None:
    assert create_input(unit="").get("unit") is None

  def test_normalizes_a_work_type_code_or_bare_kind_to_upper_case(self) -> None:
    assert create_input(housework_type="stad")["housework_type"] == "STAD"
    assert create_input(housework_type="rut")["housework_type"] == "RUT"
    assert create_input(type="vara", housework_type="installation_solceller")["housework_type"] == "INSTALLATION_SOLCELLER"

  @pytest.mark.parametrize("value", ["", "  ", None])
  def test_treats_an_empty_whitespace_or_null_housework_type_as_no_flag(self, value: str | None) -> None:
    assert create_input(housework_type=value).get("housework_type") is None

  def test_rejects_free_text_and_a_bare_gron_teknik_kind(self) -> None:
    assert not safe_parse(CreateArticleSchema, {**BASE, "housework_type": "Snickeri"}).success
    assert not safe_parse(CreateArticleSchema, {**BASE, "housework_type": "1"}).success
    green = safe_parse(CreateArticleSchema, {**BASE, "housework_type": "GRON_TEKNIK"})
    assert green.error is not None
    assert "INSTALLATION_LADDPUNKT" in green.error.issues[0].message


class TestUpdateArticleSchema:
  def test_accepts_a_currency_only_update_and_leaves_an_omitted_currency_untouched(self) -> None:
    assert update_input(currency="usd") == {"currency": "USD"}
    assert "currency" not in update_input(name="Nytt namn")

  def test_normalizes_a_housework_type_leaves_an_omitted_one_untouched_and_clears(self) -> None:
    assert update_input(housework_type="malning")["housework_type"] == "MALNING"
    assert update_input(housework_type="INSTALLATION_LAGRING")["housework_type"] == "INSTALLATION_LAGRING"
    assert "housework_type" not in update_input(name="Nytt namn")
    for cleared in (None, "", "  "):
      assert update_input(housework_type=cleared) == {"housework_type": None}
    assert not safe_parse(UpdateArticleSchema, {"housework_type": "Snickeri"}).success


@pytest.mark.asyncio
class TestCreateArticle:
  async def test_dry_run_answers_the_row_with_the_registers_defaults_and_writes_nothing(self, ctx: OperationContext) -> None:
    outcome = await create_article(ctx, create_input(notes="", ean=""), dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    expected = {"name": "EU-konsulting", "type": "tjanst", "unit": "st", "vat_rate": 25, "currency": "SEK", "notes": None, "ean": None}
    assert {k: outcome.preview[k] for k in expected} == expected
    assert await article_count(ctx.session, ctx.company_id) == 0

  async def test_refuses_an_inactive_class_1_3_posting_account_as_accounts_not_in_chart(self, ctx: OperationContext) -> None:
    await insert_account(ctx.session, ctx.company_id, ctx.user_id, "3011", is_active=False)
    outcome = await create_article(ctx, create_input(revenue_account="3011"))
    assert (outcome.ok, outcome.code, outcome.details) == (False, "ACCOUNTS_NOT_IN_CHART", {"account_numbers": ["3011"]})
    assert await article_count(ctx.session, ctx.company_id) == 0

  async def test_refuses_an_account_outside_classes_1_3(self, ctx: OperationContext) -> None:
    # The schema only lets a 1xxx-3xxx number through, so the chart row is what says class 5.
    await insert_account(ctx.session, ctx.company_id, ctx.user_id, "3011")
    await ctx.session.execute(text("UPDATE chart_of_accounts SET account_class = 5 WHERE company_id = :c AND account_number = '3011'"), {"c": ctx.company_id})
    outcome = await create_article(ctx, create_input(revenue_account="3011"))
    assert (outcome.ok, outcome.code) == (False, "ARTICLE_REVENUE_ACCOUNT_INVALID")

  async def test_answers_a_duplicate_article_number_with_its_code(self, ctx: OperationContext) -> None:
    await insert_article(ctx.session, ctx.company_id, ctx.user_id, article_number="A-1")
    outcome = await create_article(ctx, create_input(article_number="A-1"))
    assert (outcome.ok, outcome.code, outcome.details) == (False, "ARTICLE_DUPLICATE_NUMBER", {"articleNumber": "A-1"})

  async def test_inserts_the_row_with_null_for_empty_optional_texts(self, ctx: OperationContext) -> None:
    outcome = await create_article(ctx, create_input(name_en="", notes=" "))
    assert (outcome.ok, outcome.created) == (True, True)
    stored = await row(ctx.session, "articles", outcome.data["id"])
    assert (stored["name"], stored["name_en"], stored["notes"]) == ("EU-konsulting", None, None)
    assert (stored["user_id"], stored["company_id"]) == (ctx.user_id, ctx.company_id)

  async def test_trims_optional_texts_as_js_does(self, ctx: OperationContext) -> None:
    # String.trim() drops U+FEFF and keeps U+0085; str.strip() does the opposite.
    outcome = await create_article(ctx, create_input(name_en="\ufeff", notes="\ufeff ", ean="\x85"), dry_run=True)
    assert (outcome.preview["name_en"], outcome.preview["notes"], outcome.preview["ean"]) == (None, None, "\x85")


@pytest.mark.asyncio
class TestUpdateArticle:
  async def test_sets_only_the_fields_sent_and_a_cleared_optional_text_as_null(self, ctx: OperationContext) -> None:
    article = await insert_article(ctx.session, ctx.company_id, ctx.user_id, name="Takarbete", notes="gammal", ean="123")
    outcome = await update_article(ctx, str(article), update_input(price_excl_vat=1000, notes=""))
    assert outcome.ok
    stored = await row(ctx.session, "articles", article)
    assert (stored["price_excl_vat"], stored["notes"], stored["ean"], stored["name"]) == (1000, None, "123", "Takarbete")

  async def test_answers_not_found_for_an_article_outside_the_company(self, ctx: OperationContext) -> None:
    outcome = await update_article(ctx, str(uuid4()), update_input(name="X"))
    assert (outcome.ok, outcome.code) == (False, "ARTICLE_NOT_FOUND")

  async def test_dry_run_names_the_article_and_the_changes_and_writes_nothing(self, ctx: OperationContext) -> None:
    article = await insert_article(ctx.session, ctx.company_id, ctx.user_id, name="Takarbete", article_number="A-0001")
    outcome = await update_article(ctx, str(article), update_input(active=False), dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    expected = {"article_id": str(article), "id": str(article), "name": "Takarbete", "article_number": "A-0001", "changes": {"active": False}}
    assert {k: outcome.preview[k] for k in expected} == expected
    assert (await row(ctx.session, "articles", article))["active"] is True

  async def test_dry_run_answers_the_article_as_it_is_beside_the_changes_every_field_an_update_can_set(self, ctx: OperationContext) -> None:
    stored = {
      "name": "Takarbete",
      "name_en": None,
      "type": "tjanst",
      "unit": "tim",
      "price_excl_vat": 1180,
      "vat_rate": 25,
      "currency": "EUR",
      "revenue_account": "3041",
      "cost_price": None,
      "ean": None,
      "housework_type": "BYGG",
      "notes": None,
      "article_number": "920",
      "active": True,
    }
    article = await insert_article(ctx.session, ctx.company_id, ctx.user_id, **stored)
    outcome = await update_article(ctx, str(article), update_input(price_excl_vat=1220), dry_run=True)
    assert outcome.preview["current"] == stored
    assert outcome.preview["changes"] == {"price_excl_vat": 1220}
