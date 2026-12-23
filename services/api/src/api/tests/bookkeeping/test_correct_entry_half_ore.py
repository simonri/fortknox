"""Port of src/lib/core/bookkeeping/__tests__/correct-entry-half-ore.tool.test.ts (1 case): correct_entry against the real
balance trigger.

A line stored unlike the balance check read it got past the check, was refused at commit, and left a cancelled storno
in the series. 1.005 is an exact half whose binary sits below it, the input that told the two apart.
"""

from decimal import Decimal

import pytest
from api.bookkeeping.storno_service import correct_entry
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, insert_accounts
from api.tests.bookkeeping.journal_fixtures import entry
from api.tests.fixtures.pg import seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def test_posts_a_half_ore_line_as_the_balance_check_read_it_storno_and_correction_both(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)
  s = await seed_company(session)
  await insert_accounts(session, s.company_id, s.user_id, "1930", "5420")
  original = await entry(session, s, number=1)

  result = await correct_entry(
    session,
    s.company_id,
    s.user_id,
    str(original),
    [
      {"account_number": "5420", "debit_amount": 1.005, "credit_amount": 0},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 1.01},
    ],
  )

  assert result["reversal"]["status"] == "posted"
  assert result["corrected"]["status"] == "posted"
  lines = await session.execute(
    text("SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = :e ORDER BY sort_order"),
    {"e": result["corrected"]["id"]},
  )
  assert [tuple(line) for line in lines] == [("5420", Decimal("1.01"), Decimal(0)), ("1930", Decimal(0), Decimal("1.01"))]
