"""Port of tests/sim/fixed-asset-note.sim.test.ts: the anläggningsnot of each closed year against the answer key. The
Inventarier post opens with what the books held at the start of the year and shows what they booked in it, also in the year
the register took over an asset depreciated by hand until the middle of the year, with what was already depreciated stated
per that day."""

import pytest
from api.tests.sim.judge.readings import CLOSED_YEARS, KEY, assert_kronor, report_of

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("year", CLOSED_YEARS)
async def test_inventarier_opens_with_what_the_books_held_and_shows_what_they_booked_in_the_year(year: int) -> None:
  report = await report_of(year)
  note = next(note for note in report["noter"] if note.get("fixedAssets"))
  table = next((table for table in note["fixedAssets"] if table["post"] == "InventarierVerktygInstallationer"), None)
  assert table is not None, f"no Inventarier table in {year}"
  rows = [row for block in table["blocks"] for row in block["rows"]]

  def amount(key: str) -> float:
    return next((row["amount"] for row in rows if row["key"] == key), 0)

  expected = KEY.fixed_asset_note[year]
  assert_kronor(amount("cost.opening"), expected.cost_opening)
  assert_kronor(amount("cost.inkop"), expected.purchases)
  assert_kronor(amount("cost.closing"), expected.cost_opening + expected.purchases)
  assert_kronor(amount("depreciation.opening"), expected.accumulated_opening)
  assert_kronor(amount("depreciation.arets"), expected.depreciation)
  assert_kronor(amount("depreciation.closing"), expected.accumulated_opening + expected.depreciation)
  assert [warning for warning in report["warnings"] if warning.startswith("Anläggningsnot")] == []
