"""Port of src/lib/transactions/__tests__/categorize-core.fail-closed.test.ts (5): categorize_matched_transaction fails
closed on the engine's null return (#1947) and pre-checks a private marking in a locked period (#1661).

On a null entry NOTHING is written (no transactions update, no counterparty template, no event) and the caller gets a
structured 400 whose errorCode tells a closed period (PERIOD_LOCKED) from a missing one (NO_OPEN_PERIOD_FOR_DATE).
The TS's queued reads up to the engine are database rows: settings, no cash account, a closed 2024 räkenskapsår (no
OPEN period covers the date, the earliest start is not after it; ensureFiscalPeriod's upsert is refused).
"""

from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.tests.banking.categorize_core_world import Core, core, missing_sek_value_error, mute_propagation, set_settings, tx
from api.tests.banking.conftest import fetch_row
from api.tests.ledger.conftest import insert_period
from api.transactions.categorize_core import categorize_matched_transaction
from sqlalchemy import text

pytestmark = pytest.mark.asyncio
__all__ = ["core"]


@pytest_asyncio.fixture
async def world(core: Core, monkeypatch: pytest.MonkeyPatch) -> Core:
  mute_propagation(monkeypatch, core)
  core.entry = None  # the engine's no-open-period null return
  await set_settings(core.session, core.company, entity_type="aktiebolag", fiscal_year_start_month=1)
  period = await insert_period(core.session, core.company, core.user.id, start=date(2024, 1, 1), end=date(2024, 12, 31))
  await core.session.execute(text("UPDATE fiscal_periods SET is_closed = true WHERE id = :p"), {"p": period})
  return core


async def categorize(c: Core, category: str) -> tuple[str, dict[str, Any]]:
  tx_id = await tx(c.session, c.company, c.user, amount=-1200, tx_date=date(2024, 11, 15), description="PROGRAMVARA AB", amount_sek=-1200, exchange_rate=1)
  return tx_id, dict(await categorize_matched_transaction(c.session, c.user.id, c.company, tx_id, {"category": category}))


async def unwritten(c: Core, tx_id: str) -> None:
  row = await fetch_row(c.session, "transactions", tx_id)  # type: ignore[arg-type]
  assert (row["journal_entry_id"], row["is_business"], row["category"]) == (None, None, "uncategorized")


async def test_refuses_with_period_locked_and_writes_nothing_when_the_covering_year_is_closed(world: Core) -> None:
  world.period_lock = {"locked": True, "reason": "period_is_closed", "fiscal_period_id": "fp-2024"}

  tx_id, result = await categorize(world, "expense_software")

  assert result["status"] == 400
  assert result["errorCode"] == "PERIOD_LOCKED"
  assert result["error"] == "Bokföringen är låst för denna period."
  assert "data" not in result
  # The #1947 defect: the update ran anyway. Nothing may be written now.
  await unwritten(world, tx_id)
  assert world.upserts == []
  assert world.reversed == []
  assert world.emitted == []
  assert [(str(c), d) for c, d in world.period_lock_calls] == [(str(world.company), "2024-11-15")]


async def test_refuses_with_no_open_period_for_date_and_writes_nothing_when_no_period_exists(world: Core) -> None:
  world.period_lock = {"locked": False, "reason": "no_fiscal_period"}

  tx_id, result = await categorize(world, "expense_software")

  assert result["status"] == 400
  assert result["errorCode"] == "NO_OPEN_PERIOD_FOR_DATE"
  assert "räkenskapsperiod" in result["error"]
  await unwritten(world, tx_id)
  assert world.upserts == []


async def test_private_marking_refuses_with_private_period_locked_before_the_engine_runs(world: Core) -> None:
  world.period_lock = {"locked": True, "reason": "period_locked_at_set", "fiscal_period_id": "fp-2024"}

  tx_id, result = await categorize(world, "private")

  assert result["status"] == 400
  assert result["errorCode"] == "TX_CATEGORIZE_PRIVATE_PERIOD_LOCKED"
  assert "Ignorera" in result["error"]
  assert "data" not in result
  # A private marking is a real booking, so the lock applies; the pre-check answers before the engine runs.
  assert world.created == []
  await unwritten(world, tx_id)
  assert world.upserts == []


async def test_keeps_period_locked_for_a_business_categorization_in_the_same_period(world: Core) -> None:
  world.period_lock = {"locked": True, "reason": "period_locked_at_set", "fiscal_period_id": "fp-2024"}

  _, result = await categorize(world, "expense_software")

  assert result["status"] == 400
  assert result["errorCode"] == "PERIOD_LOCKED"


async def test_a_foreign_row_without_a_sek_value_is_refused_with_tx_missing_sek_value_and_writes_nothing(world: Core) -> None:
  # Agent feedback seq 887729: a coded 400, not a rethrow the approval executor would turn into an uncoded one.
  await world.session.execute(text("UPDATE fiscal_periods SET is_closed = false WHERE company_id = :c"), {"c": world.company})
  world.period_lock = {"locked": False}
  world.entry = missing_sek_value_error()
  tx_id = await tx(world.session, world.company, world.user, amount=-200, currency="CAD", tx_date=date(2024, 11, 15), description="PROGRAMVARA AB")

  result = dict(await categorize_matched_transaction(world.session, world.user.id, world.company, tx_id, {"category": "private"}))

  assert result["status"] == 400
  assert result["errorCode"] == "TX_MISSING_SEK_VALUE"
  assert "saknar SEK-belopp och växelkurs" in result["error"]
  assert "data" not in result
  await unwritten(world, tx_id)
  assert world.upserts == []
  assert world.reversed == []
