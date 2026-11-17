"""Port of tests/pg/categorization-templates-learning.pg.test.ts (migration
20260711100000_categorization_templates_learning_fix): the exact column set the learning path writes
(counterparty-templates.ts insertOrUpdateTemplate, without user_id) inserts cleanly; one template per
(company_id, counterparty_name); the company FK still holds."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LIB_INSERT_COLUMNS = """
  company_id, counterparty_name, counterparty_aliases,
  debit_account, credit_account, vat_treatment, vat_account,
  category, line_pattern, occurrence_count, confidence,
  last_seen_date, source"""


async def insert_template(session: AsyncSession, company_id: UUID, counterparty_name: str) -> list[Any]:
  rows = await session.execute(
    text(f"""
      INSERT INTO categorization_templates ({LIB_INSERT_COLUMNS})
      VALUES (:c, :name, ARRAY['telia sverige ab'], '6200', '1930',
              'standard_25', '2641', NULL, NULL, 1, 0.45, '2026-06-15', 'user_approved')
      RETURNING id, company_id, user_id, is_active
    """),
    {"c": company_id, "name": counterparty_name},
  )
  return list(rows.mappings().all())


class TestCategorizationTemplatesLearningWriteContract:
  async def test_accepts_the_exact_column_set_the_lib_writes_no_user_id(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    rows = await insert_template(session, s.company_id, f"telia-{uuid4()}")
    assert len(rows) == 1
    assert rows[0]["company_id"] == s.company_id
    assert rows[0]["user_id"] is None
    assert rows[0]["is_active"] is True

  async def test_enforces_one_template_per_company_id_counterparty_name(self, session: AsyncSession) -> None:
    s = await seed_company(session)
    name = f"telia-{uuid4()}"
    await insert_template(session, s.company_id, name)
    async with refused(session) as refusal:
      await insert_template(session, s.company_id, name)
    assert refusal.sqlstate == "23505"

  async def test_allows_the_same_counterparty_name_in_different_companies(self, session: AsyncSession) -> None:
    a = await seed_company(session)
    b = await seed_company(session)
    name = f"telia-{uuid4()}"
    await insert_template(session, a.company_id, name)
    assert len(await insert_template(session, b.company_id, name)) == 1

  async def test_still_rejects_a_company_id_that_is_not_a_real_company_fk_intact(self, session: AsyncSession) -> None:
    async with refused(session) as refusal:
      await insert_template(session, uuid4(), f"ghost-{uuid4()}")
    assert refusal.sqlstate == "23503"
