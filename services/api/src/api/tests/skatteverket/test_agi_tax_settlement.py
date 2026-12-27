"""Port of src/extensions/general/skatteverket/__tests__/agi-tax-settlement.test.ts, against real agi_declarations rows."""

from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from api.skatteverket import agi_tax_settlement
from api.skatteverket.agi_tax_settlement import settle_agi_tax_payments
from api.tests.banking.enable_banking_harness import RecordingLog
from api.tests.banking.ingest_world import failing_statement, statements
from api.tests.salary.conftest import refuse
from api.tests.skatteverket.world import World
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

JUNE_12 = datetime(2026, 6, 12, tzinfo=UTC)


def agi(**values: Any) -> dict[str, Any]:
  """The test environment's one combined row."""
  return {"transaktionsdatum": "2026-06-12", "transaktionstext": "Arbetsgivardeklaration 202605", "belopp_skatteverket": -9675, **values}


def tax(**values: Any) -> dict[str, Any]:
  return agi(**{"transaktionstext": "Avdragen skatt maj 2026", "belopp_skatteverket": -3391, **values})


def avgift(**values: Any) -> dict[str, Any]:
  return agi(**{"transaktionstext": "Arbetsgivaravgift maj 2026", "belopp_skatteverket": -6284, **values})


class Settlement:
  def __init__(self, world: World, company_id: str) -> None:
    self.world = world
    self.company_id = company_id
    self.log = RecordingLog()
    world.monkeypatch.setattr(agi_tax_settlement, "log", self.log)

  async def declare(self, month: int = 5, total_tax: str = "3391", total_avgifter: str = "6284", company_id: str | None = None) -> None:
    await self.world.insert(
      "agi_declarations",
      company_id=company_id or self.company_id,
      user_id=self.world.user.id,
      period_year=2026,
      period_month=month,
      total_tax=Decimal(total_tax),
      total_avgifter=Decimal(total_avgifter),
      xml_content="<x/>",
      individuppgifter="[]",
    )

  async def settle(self, *rows: Mapping[str, Any], saldo: str = "0") -> int:
    return await settle_agi_tax_payments(self.world.session, self.company_id, rows, Decimal(saldo))

  async def settle_reading(self, *rows: Mapping[str, Any], saldo: str = "0") -> tuple[int, int]:
    """How many settled, and how many statements it ran."""
    async with statements(self.world.session) as ran:
      settled = await self.settle(*rows, saldo=saldo)
    return settled, len([statement for statement in ran if "agi_declarations" in statement])

  async def paid(self, company_id: str | None = None) -> dict[int, datetime | None]:
    rows = await self.world.session.execute(
      text("SELECT period_month, tax_paid_at FROM agi_declarations WHERE company_id = :c"), {"c": company_id or self.company_id}
    )
    return {row.period_month: row.tax_paid_at for row in rows}


@pytest_asyncio.fixture
async def books(world: World) -> Settlement:
  """A company with May declared: tax 3391, avgifter 6284."""
  settlement = Settlement(world, await world.company("556123-4567"))
  await settlement.declare()
  return settlement


class TestCombinedRow:
  async def test_settles_on_the_period_and_the_exact_amount(self, books: Settlement) -> None:
    other = await books.world.company("556123-4568")
    await books.declare(company_id=other)
    assert await books.settle(agi(), saldo="1500") == 1
    assert await books.paid() == {5: JUNE_12}
    assert await books.paid(other) == {5: None}

  async def test_an_already_paid_declaration_is_left_alone(self, books: Settlement) -> None:
    assert await books.settle(agi()) == 1
    assert await books.settle(agi(transaktionsdatum="2026-06-20")) == 0
    assert await books.paid() == {5: JUNE_12}

  async def test_nothing_settles_in_deficit(self, books: Settlement) -> None:
    assert await books.settle_reading(agi(), saldo="-0.01") == (0, 0)
    assert await books.paid() == {5: None}

  async def test_skips_mismatches_down_to_the_ore(self, books: Settlement) -> None:
    assert await books.settle(agi(belopp_skatteverket=-9675.01), agi(belopp_skatteverket=-9674)) == 0
    assert await books.paid() == {5: None}
    # Refusing leaves a trace to diagnose, amounts only.
    [(message, fields)] = books.log.calls["info"]
    assert message == "agi settlement candidates did not match declared amounts"
    assert (fields["period"], fields["declaredTaxOre"], fields["declaredAvgifterOre"]) == ("2026-05", 339100, 628400)
    assert (fields["combinedDrawsOre"], fields["combinedDrawCount"]) == ([967501, 967400], 2)

  async def test_compares_to_the_ore(self, books: Settlement) -> None:
    await books.declare(month=6, total_tax="3390.55", total_avgifter="6284.45")
    assert await books.settle(agi(transaktionstext="Arbetsgivardeklaration 202606")) == 1
    assert await books.paid() == {5: None, 6: JUNE_12}

  async def test_ignores_payments_in_and_rows_without_an_agi_period(self, books: Settlement) -> None:
    payment = agi(transaktionstext="Inbetalning bokförd 260610", belopp_skatteverket=9675)
    # No candidate at all: the declarations are not even read.
    assert await books.settle_reading(payment, agi(transaktionstext="Moms 202605"), agi(belopp_skatteverket=9675), saldo="1000") == (0, 0)
    assert await books.paid() == {5: None}

  async def test_settles_a_declaration_once_per_batch(self, books: Settlement) -> None:
    assert await books.settle(agi(), agi()) == 1
    assert await books.paid() == {5: JUNE_12}

  async def test_several_periods_in_one_batch(self, books: Settlement) -> None:
    await books.declare(month=6, total_tax="3400", total_avgifter="6300")
    june = agi(transaktionsdatum="2026-07-12", transaktionstext="Arbetsgivardeklaration 202606", belopp_skatteverket=-9700)
    assert await books.settle(agi(), june, saldo="250") == 2
    assert await books.paid() == {5: JUNE_12, 6: datetime(2026, 7, 12, tzinfo=UTC)}

  async def test_a_failed_lookup_answers_zero(self, books: Settlement) -> None:
    async with failing_statement(books.world.session, "FROM agi_declarations"):
      assert await books.settle(agi()) == 0
    assert await books.paid() == {5: None}
    assert [event for event, _ in books.log.calls["warn"]] == ["agi settlement lookup failed"]

  async def test_a_failed_update_answers_zero(self, books: Settlement) -> None:
    await refuse(books.world.session, "agi_declarations", when="BEFORE UPDATE")
    assert await books.settle(agi()) == 0
    assert await books.paid() == {5: None}
    assert [event for event, _ in books.log.calls["warn"]] == ["agi settlement update failed"]


class TestProductionPair:
  """Production books two rows with Swedish month names."""

  async def test_settles_on_a_pair_of_the_declared_amounts(self, books: Settlement) -> None:
    assert await books.settle(tax(), avgift(), saldo="2538") == 1
    assert await books.paid() == {5: JUNE_12}

  @pytest.mark.parametrize(("tax_day", "avgift_day"), [("2026-06-12", "2026-06-13"), ("2026-06-13", "2026-06-12")])
  async def test_settles_on_the_later_date(self, books: Settlement, tax_day: str, avgift_day: str) -> None:
    assert await books.settle(tax(transaktionsdatum=tax_day), avgift(transaktionsdatum=avgift_day)) == 1
    assert await books.paid() == {5: datetime(2026, 6, 13, tzinfo=UTC)}

  @pytest.mark.parametrize(
    "rows",
    [
      pytest.param([tax()], id="a lone tax row"),
      pytest.param([tax(), avgift(belopp_skatteverket=-6283)], id="one side mismatches"),
      pytest.param([tax(), tax(), avgift()], id="duplicate tax rows"),
      pytest.param([tax(), avgift(), avgift()], id="duplicate avgift rows"),
    ],
  )
  async def test_does_not_settle_on(self, books: Settlement, rows: list[dict[str, Any]]) -> None:
    assert await books.settle(*rows) == 0
    assert await books.paid() == {5: None}

  async def test_a_beslut_row_is_never_a_draw(self, books: Settlement) -> None:
    await books.declare(month=3)
    beslut = agi(transaktionsdatum="2026-08-12", transaktionstext="Beslut 260703 arbetsgivaravgift mars 2026", belopp_skatteverket=-2524)
    assert await books.settle_reading(beslut) == (0, 0)
    assert await books.paid() == {3: None, 5: None}

  async def test_a_beslut_row_of_the_period_does_not_block_the_pair(self, books: Settlement) -> None:
    beslut = agi(transaktionsdatum="2026-08-12", transaktionstext="Beslut 260703 arbetsgivaravgift maj 2026", belopp_skatteverket=-2524)
    assert await books.settle(tax(), avgift(), beslut) == 1
    assert await books.paid() == {5: JUNE_12}
