"""Port of src/lib/bookkeeping/__tests__/counterparty-templates-more-than-1000.test.ts (2 cases).

Product issue #58 (1000-row cap): one company holds more than 1,000 active categorization templates (1,527 in
production). An unpaged read answered an arbitrary 1,000, so a rule past the cut never matched a bank row, and the SIE
learner, not seeing it, inserted a duplicate into the UNIQUE conflict instead of updating it.

Fortknox: the reads are SQL on the session, which has no PostgREST row cap and so no pages. The TS's paged mock
becomes 1,200 real rows, and its call-log checks (two pages ordered by id; no insert, an update by the rule's id)
become what they guard: the rule past the cut matches, and the learner updates it in place.
"""

from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping.counterparty_templates import find_counterparty_templates_batch, normalize_counterparty_name, populate_templates_from_sie_vouchers
from api.tests.bookkeeping.counterparty_db import insert_template, template_row
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs
from api.tests.fixtures.accounted_rows import make_sie_voucher, make_transaction
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TELIA_TEXT = "Telia Sverige AB"
ROWS = 1200
TELIA_AT = 1100


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_counterparty_owner_stubs(monkeypatch)


async def _insert_fillers(session: AsyncSession, company_id: UUID, rows: range) -> None:
  await session.execute(
    text(
      "INSERT INTO categorization_templates (company_id, counterparty_name, counterparty_aliases, debit_account, credit_account, "
      + "vat_treatment, vat_account, category, occurrence_count, confidence, last_seen_date, source, is_active) "
      + "SELECT :c, 'leverantor nummer ' || i, '{}', '6200', '1930', 'standard_25', '2641', 'expense_telecom', 5, 0.7, "
      + "DATE '2024-06-15', 'user_approved', true FROM generate_series(CAST(:lo AS int), CAST(:hi AS int)) AS i"
    ),
    {"c": company_id, "lo": rows.start, "hi": rows.stop - 1},
  )


async def templates_with_telia_past_the_cut(session: AsyncSession, company_id: UUID) -> dict[str, Any]:
  """1,200 active templates, the company's Telia rule inserted as row 1,100."""
  await _insert_fillers(session, company_id, range(TELIA_AT))
  telia = await insert_template(session, company_id, counterparty_name=normalize_counterparty_name(TELIA_TEXT))
  await _insert_fillers(session, company_id, range(TELIA_AT + 1, ROWS))
  return telia


async def template_count(session: AsyncSession, company_id: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM categorization_templates WHERE company_id = :c"), {"c": company_id})).scalar_one()


@pytest.mark.asyncio
class TestCategorizationTemplatesPastThe1000RowPage:
  async def test_matches_a_bank_row_against_a_rule_that_sits_past_the_first_1000_templates(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    telia = await templates_with_telia_past_the_cut(session, company.company_id)
    assert await template_count(session, company.company_id) == ROWS
    tx = make_transaction(merchant_name=TELIA_TEXT, amount=-500)

    matches = await find_counterparty_templates_batch(session, company.company_id, [tx])

    assert matches[tx["id"]].template["id"] == telia["id"]

  async def test_the_sie_learner_updates_a_rule_past_the_first_1000_instead_of_inserting_a_duplicate(self, session: AsyncSession) -> None:
    company = await seed_company(session)
    telia = await templates_with_telia_past_the_cut(session, company.company_id)
    lines = [{"account": "1930", "amount": -1000}, {"account": "6212", "amount": 1000}]
    vouchers = [make_sie_voucher(description=TELIA_TEXT, number=number, lines=lines) for number in (1, 2, 3)]

    written = await populate_templates_from_sie_vouchers(session, company.company_id, vouchers)

    assert written == 1
    assert await template_count(session, company.company_id) == ROWS
    updated = await template_row(session, telia["id"])
    assert updated["debit_account"] == "6212"
