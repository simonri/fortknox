"""Port of src/lib/transactions/__tests__/categorize-core.junction-guard.test.ts (3): the transaction_voucher_links
guard of categorize_matched_transaction (#1553).

The junction rows ride along on the transaction read; a 'bank_line' row naming a posted verifikat makes the row booked
even with a NULL pointer, while a reversed verifikat or a residual 'other' row does not. The links and verifikat are
database rows; the faked engine answers null and the period lock is the TS's locked verdict.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.tests.banking.categorize_core_world import Core, core, mute_propagation, set_settings, tx
from api.tests.banking.conftest import fetch_row, replica
from api.tests.ledger.conftest import insert_entry, insert_period
from api.transactions.categorize_core import categorize_matched_transaction
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["core"]


@pytest.fixture
def world(core: Core, monkeypatch: pytest.MonkeyPatch) -> Core:
  mute_propagation(monkeypatch, core)
  core.entry = None
  core.period_lock = {"locked": True, "reason": "period_is_closed", "fiscal_period_id": "fp-2026"}
  return core


async def verifikat(session: AsyncSession, company: UUID, user: User, *, status: str = "posted") -> UUID:
  period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": company})).scalar()
  period = period or await insert_period(session, company, user.id)
  je, _ = await insert_entry(session, company, user.id, period, [("6110", 800, 0), ("1930", 0, 800)], entry_date=date(2026, 6, 11))
  if status != "posted":
    async with replica(session):
      await session.execute(text("UPDATE journal_entries SET status = :s WHERE id = :id"), {"s": status, "id": je})
  return je


async def linked_tx(c: Core, links: list[tuple[UUID, str]]) -> str:
  tx_id = await tx(c.session, c.company, c.user, amount=-800, tx_date=date(2026, 6, 11), description="UTBETALNING", amount_sek=-800, exchange_rate=1)
  async with replica(c.session):
    for je, role in links:
      await c.session.execute(
        text("""
          INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
          VALUES (:u, :c, :t, :je, -400, :role)
        """),
        {"u": c.user.id, "c": c.company, "t": UUID(tx_id), "je": je, "role": role},
      )
  return tx_id


async def run(c: Core, tx_id: str) -> dict[str, Any]:
  return dict(await categorize_matched_transaction(c.session, c.user.id, c.company, tx_id, {"category": "expense_other"}))


async def test_returns_409_and_writes_nothing_for_a_row_split_over_several_verifikat(world: Core) -> None:
  je1 = await verifikat(world.session, world.company, world.user)
  je2 = await verifikat(world.session, world.company, world.user)
  tx_id = await linked_tx(world, [(je1, "bank_line"), (je2, "bank_line")])

  result = await run(world, tx_id)

  assert result["status"] == 409
  assert "already has a journal entry" in result["error"]
  row = await fetch_row(world.session, "transactions", UUID(tx_id))
  assert (row["journal_entry_id"], row["category"]) == (None, "uncategorized")
  assert world.created == []


async def test_lets_a_row_whose_bank_line_link_names_a_reversed_verifikat_past_the_guard(world: Core) -> None:
  await set_settings(world.session, world.company, entity_type="aktiebolag", fiscal_year_start_month=1)
  je = await verifikat(world.session, world.company, world.user, status="reversed")
  tx_id = await linked_tx(world, [(je, "bank_line")])

  result = await run(world, tx_id)

  assert result["status"] != 409
  assert world.created != []


async def test_lets_a_row_carrying_only_a_residual_other_row_past_the_guard(world: Core) -> None:
  await set_settings(world.session, world.company, entity_type="aktiebolag", fiscal_year_start_month=1)
  je = await verifikat(world.session, world.company, world.user)
  tx_id = await linked_tx(world, [(je, "other")])

  result = await run(world, tx_id)

  # Reached the engine (which fails closed on the locked period here): the junction guard did not fire.
  assert result["status"] != 409
  assert world.created != []
