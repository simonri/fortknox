"""Port of src/lib/rules/__tests__/service.test.ts (2 of 4 cases): list_rules against real categorization_templates
rows. The two 42703 cases read databases without the always_review or mode column; Fortknox's schema has both, so there
is no fallback to cover."""

from uuid import UUID

import pytest
from api.bookkeeping.rules_service import list_rules
from api.models.user import User
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestListRules:
  async def test_returns_every_rule_past_the_1000_row_page_id_breaking_the_occurrence_and_updated_at_ties(
    self, session: AsyncSession, user: User, company: UUID
  ) -> None:
    await session.execute(
      text("""
        INSERT INTO categorization_templates (user_id, company_id, counterparty_name, debit_account, credit_account, occurrence_count, confidence,
                                              source, mode, created_at, updated_at)
        SELECT :u, :c, 'leverantor ' || i, '6540', '1930', 1, 0.9, 'auto_learned', 'propose', '2026-01-01', '2026-01-01'
          FROM generate_series(1, 1200) i
      """),
      {"u": user.id, "c": company},
    )

    rules = await list_rules(session, company)

    assert len(rules) == 1200
    ids = [str(r["id"]) for r in rules]
    assert ids == sorted(ids)

  async def test_throws_any_other_read_error(self, session: AsyncSession, user: User, company: UUID) -> None:
    await session.execute(
      text("""
        INSERT INTO categorization_templates (user_id, company_id, counterparty_name, debit_account, credit_account, occurrence_count, confidence,
                                              source, mode)
        VALUES (:u, :c, 'leverantor 1', '6540', '1930', 1, 0.9, 'auto_learned', 'propose')
      """),
      {"u": user.id, "c": company},
    )
    # A temp view shadows the table, so the read outlasts the statement timeout.
    await session.execute(
      text("CREATE TEMP VIEW categorization_templates AS SELECT * FROM public.categorization_templates WHERE CAST(pg_sleep(5) AS text) IS NOT NULL")
    )
    await session.execute(text("SET LOCAL statement_timeout = '50ms'"))

    with pytest.raises(DBAPIError, match="canceling statement due to statement timeout"):
      await list_rules(session, company)
