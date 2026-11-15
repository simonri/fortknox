"""Port of tests/pg/ai-usage-events.pg.test.ts: ai_usage_events keeps the tokens of every model call, and the
ai_cost_daily view prices them from ai_model_prices in kronor.

The third TS case ('shows a company member nothing') only asserted grants for the `authenticated` role, which
Fortknox does not have; it is dropped under PLAN 4.1 step 4 (the API is the only database client).
"""

from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestAiUsageEventsAndAiCostDaily:
  async def test_prices_a_call_from_the_price_table(self, session: AsyncSession) -> None:
    # 1M input + 1M output Haiku tokens at 10.5 SEK/USD.
    feature = f"test_{uuid4().hex[:8]}"
    await session.execute(
      text("""
        INSERT INTO ai_usage_events (company_id, feature, tier, model, input_tokens, output_tokens)
        VALUES (:c, :f, 'cheap', 'eu.anthropic.claude-haiku-4-5-20251001-v1:0', 1000000, 1000000)
      """),
      {"c": uuid4(), "f": feature},
    )
    rows = (await session.execute(text("SELECT calls, cost_sek FROM ai_cost_daily WHERE feature = :f"), {"f": feature})).all()
    assert len(rows) == 1
    assert int(rows[0].calls) == 1
    # (1M * $1 + 1M * $5) / 1M * 10.5
    assert rows[0].cost_sek == Decimal("63")

  async def test_leaves_a_call_to_an_unpriced_model_with_its_tokens_and_no_cost(self, session: AsyncSession) -> None:
    feature = f"test_{uuid4().hex[:8]}"
    await session.execute(
      text("INSERT INTO ai_usage_events (feature, model, input_tokens) VALUES (:f, 'some-new-model', 500)"),
      {"f": feature},
    )
    row = (await session.execute(text("SELECT input_tokens, cost_sek FROM ai_cost_daily WHERE feature = :f"), {"f": feature})).one()
    assert int(row.input_tokens) == 500
    assert row.cost_sek is None
