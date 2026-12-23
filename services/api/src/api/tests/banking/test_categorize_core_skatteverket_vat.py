"""Port of src/lib/transactions/__tests__/categorize-core.skatteverket-vat.test.ts (3).

crm#1275: a payment to Skatteverket was booked under "Resor" (5890 with 25 % moms). Such a payment moves money to the
skattekonto and carries no moms, so the categorize path refuses any booking that would post moms on one, whatever
category, template or account produced it. The refusal lands with buildCategorizeMapping (banking.delta.17)."""

from datetime import date
from typing import Any

import pytest
import pytest_asyncio
from api.tests.banking.categorize_core_world import Core, behind_categorize_core, core, mute_propagation, set_settings, tx
from api.tests.ledger.conftest import insert_account, insert_period
from api.transactions.categorize_core import categorize_matched_transaction

pytestmark = pytest.mark.asyncio
__all__ = ["core"]

SKV_TEXT = "SKATTEVERKET     BG 0000050501055 Bg-bet. via internet"


@pytest_asyncio.fixture
async def world(core: Core, monkeypatch: pytest.MonkeyPatch) -> Core:
  mute_propagation(monkeypatch, core)
  await set_settings(core.session, core.company, entity_type="aktiebolag", fiscal_year_start_month=1, vat_registered=True)
  await insert_period(core.session, core.company, core.user.id)
  return core


async def run(c: Core, opts: Any, *, description: str = SKV_TEXT, amount: int = -12225) -> dict[str, Any]:
  tx_id = await tx(
    c.session,
    c.company,
    c.user,
    amount=amount,
    amount_sek=amount,
    exchange_rate=1,
    tx_date=date(2026, 10, 13),
    description=description,
    original_description=description,
  )
  return dict(await categorize_matched_transaction(c.session, c.user.id, c.company, tx_id, opts))


@behind_categorize_core("buildCategorizeMapping refuses moms on a payment to Skatteverket")
async def test_refuses_the_travel_category_with_25_percent_moms_on_a_skatteverket_payment(world: Core) -> None:
  result = await run(world, {"category": "expense_travel", "vatTreatment": "standard_25"})
  assert result["status"] == 400
  assert "Skatteverket har ingen moms" in result["error"]
  assert world.created == []


async def test_books_the_same_line_on_the_skattekonto_without_moms(world: Core) -> None:
  await insert_account(world.session, world.company, world.user.id, "1630")
  result = await run(world, {"category": "expense_other", "vatTreatment": "exempt", "accountOverride": "1630"})
  assert "error" not in result
  mapping = world.created[0]["mapping"]
  assert (mapping["debit_account"], mapping["vat_lines"]) == ("1630", [])


async def test_still_books_moms_on_an_ordinary_purchase(world: Core) -> None:
  result = await run(world, {"category": "expense_travel", "vatTreatment": "reduced_6"}, description="SJ AB", amount=-1250)
  assert "error" not in result
  assert [line["account_number"] for line in world.created[0]["mapping"]["vat_lines"]] == ["2641"]
