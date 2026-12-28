"""Port of tests/pg/invoice-article-number.pg.test.ts (crm#1084). invoice_items.article_number is a frozen copy of the
article's number taken when the line is written: renumbering or deleting the article must never change what an issued
invoice prints. company_settings.invoice_show_article_number decides whether it is printed, off by default, and a company
member writes it like the other invoice layout switches.

RLS decided who writes the setting; here PUT /settings does, for the caller's own company.
"""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.models.user import User
from api.tests.fixtures.pg import Seeded, refused, scalar, seed_company
from api.tests.invoicing.conftest import insert_customer, insert_invoice, insert_items, upsert_settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def line_from_article(session: AsyncSession, s: Seeded) -> tuple[UUID, UUID, UUID]:
  """(article, invoice, item)"""
  article_id, item_id = uuid4(), uuid4()
  await session.execute(
    text("INSERT INTO articles (id, company_id, user_id, name, name_en, article_number) VALUES (:id, :c, :u, 'Konsulttimme', 'Consulting hour', 'A-100')"),
    {"id": article_id, "c": s.company_id, "u": s.user_id},
  )
  customer = await insert_customer(session, s.company_id, s.user_id, "Customer Ltd", customer_type="eu_business", language="en")
  invoice_id = await insert_invoice(
    session,
    s.company_id,
    s.user_id,
    status="sent",
    invoice_number="F-1",
    customer_id=customer,
    subtotal=1000,
    vat_amount=0,
    total=1000,
    paid_amount=0,
    remaining_amount=1000,
    vat_rate=0,
    vat_treatment="reverse_charge",
  )
  line = {"description": "Consulting hour", "quantity": 1, "unit": "tim", "unit_price": 1000, "line_total": 1000, "vat_rate": 0, "vat_amount": 0}
  await insert_items(session, invoice_id, [{**line, "id": item_id, "article_id": article_id, "article_number": "A-100"}])
  return article_id, invoice_id, item_id


async def read_line(session: AsyncSession, item_id: UUID) -> dict[str, Any]:
  row = await session.execute(text("SELECT article_id, article_number, description FROM invoice_items WHERE id = :i"), {"i": item_id})
  return dict(row.mappings().one())


async def shows_article_number(session: AsyncSession, company_id: UUID) -> bool:
  return await scalar(session, "SELECT invoice_show_article_number FROM company_settings WHERE company_id = :c", c=company_id)


class TestInvoiceItemsArticleNumber:
  async def test_is_null_on_a_line_written_without_one(self, session: AsyncSession) -> None:
    _, invoice_id, _ = await line_from_article(session, await seed_company(session))
    item_id = await scalar(
      session,
      """
        INSERT INTO invoice_items (invoice_id, sort_order, description, quantity, unit, unit_price, line_total, vat_rate, vat_amount)
        VALUES (:i, 1, 'Fri text', 1, 'st', 10, 10, 0, 0) RETURNING id
      """,
      i=invoice_id,
    )
    assert (await read_line(session, item_id))["article_number"] is None

  async def test_keeps_the_number_it_was_written_with_when_the_article_is_renumbered(self, session: AsyncSession) -> None:
    article_id, _, item_id = await line_from_article(session, await seed_company(session))
    await session.execute(text("UPDATE articles SET article_number = 'B-200' WHERE id = :a"), {"a": article_id})
    line = await read_line(session, item_id)
    assert (line["article_id"], line["article_number"]) == (article_id, "A-100")

  async def test_keeps_the_number_and_the_text_when_the_article_is_deleted(self, session: AsyncSession) -> None:
    article_id, _, item_id = await line_from_article(session, await seed_company(session))
    await session.execute(text("DELETE FROM articles WHERE id = :a"), {"a": article_id})
    assert await read_line(session, item_id) == {"article_id": None, "article_number": "A-100", "description": "Consulting hour"}


class TestInvoiceShowArticleNumber:
  async def test_is_off_for_a_new_company(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await upsert_settings(session, s.company_id, s.user_id)
    assert await shows_article_number(session, s.company_id) is False

  async def test_refuses_null_the_pdf_and_the_e_invoice_read_a_plain_on_off(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    await upsert_settings(session, s.company_id, s.user_id)
    async with refused(session, "null value"):
      await session.execute(text("UPDATE company_settings SET invoice_show_article_number = NULL WHERE company_id = :c"), {"c": s.company_id})

  async def test_is_written_by_a_member_of_the_company_and_not_by_anyone_else(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await upsert_settings(session, company, user.id)
    foreign = await seed_company(session)
    await upsert_settings(session, foreign.company_id, foreign.user_id)

    res = await client.put("/settings", json={"invoice_show_article_number": True})
    assert res.status_code == 200, res.text
    assert await shows_article_number(session, company) is True
    # The caller is a stranger to the other company, also with it as their active one.
    await session.execute(text("UPDATE user_preferences SET active_company_id = :c WHERE user_id = :u"), {"c": foreign.company_id, "u": user.id})
    await client.put("/settings", json={"invoice_show_article_number": True})
    assert await shows_article_number(session, foreign.company_id) is False
