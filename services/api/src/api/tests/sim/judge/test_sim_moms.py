"""Port of tests/sim/moms.sim.test.ts: every momsdeklaration of the company's life against the sales and purchases behind
it, then against the ledger the settlement left behind."""

from dataclasses import asdict

import pytest
from api.tests.sim.answer_key import vat_key
from api.tests.sim.doors import Answer
from api.tests.sim.generate import VatSettlement
from api.tests.sim.judge.readings import COMPANY, KEY, call

QUARTERS = [event for event in COMPANY.plan.events if isinstance(event, VatSettlement)]

pytestmark = [
  pytest.mark.asyncio,
  pytest.mark.parametrize("quarter", QUARTERS, ids=[vat_key(event.year, event.quarter) for event in QUARTERS]),
]


async def report(quarter: VatSettlement) -> Answer:
  return await call("gnubok_get_vat_report", period_type="quarterly", year=quarter.year, period=quarter.quarter)


def expected_rutor(quarter: VatSettlement) -> dict[str, float]:
  boxes = asdict(KEY.vat[vat_key(quarter.year, quarter.quarter)])
  return {box: float(amount) for box, amount in boxes.items() if box != "filed_net"}


async def test_has_every_ruta_the_sales_and_purchases_give(quarter: VatSettlement) -> None:
  rutor, expected = (await report(quarter))["rutor"], expected_rutor(quarter)
  assert {box: float(rutor[box]) for box in expected} == expected


async def test_reports_nothing_in_the_rutor_this_company_has_no_business_in(quarter: VatSettlement) -> None:
  rutor, expected = (await report(quarter))["rutor"], expected_rutor(quarter)
  assert {box: amount for box, amount in rutor.items() if box not in expected and amount != 0} == {}


async def test_states_the_whole_kronor_that_are_filed(quarter: VatSettlement) -> None:
  filed_net = KEY.vat[vat_key(quarter.year, quarter.quarter)].filed_net
  assert f"{abs(filed_net)} kr" in (await report(quarter))["summary"]


async def test_lists_exactly_the_eu_sales_of_ruta_39(quarter: VatSettlement) -> None:
  listed = await call("gnubok_get_periodisk_sammanstallning", period_type="quarterly", year=quarter.year, period=quarter.quarter)
  assert listed["totals"]["services"] == int(KEY.vat[vat_key(quarter.year, quarter.quarter)].ruta39)
