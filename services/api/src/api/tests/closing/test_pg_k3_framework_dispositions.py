"""Port of src/lib/bokslut/__tests__/k3-framework-dispositions.test.ts (7 cases). The builder books no uppskjuten skatt on
obeskattade reserver (K3 29.37): in juridisk person the reserves stay at gross and the 79,4/20,6 split belongs to the
koncernredovisning, so the proposal chain is framework-independent and no uppskjuten_skatt proposal appears. A K3 year may carry
deferred tax on real temporary differences and a recognised loss (K3 29.19) under its own kind, uppskjuten_skatt_kap29: never on
the reserves, and nothing until the user has stated a difference or recognised a loss."""

from decimal import Decimal

import pytest
from api.closing.dispositions_proposal import build_dispositions_proposal
from api.models.tax import DeferredTaxAssessment
from api.reports import service as reports
from api.tests.closing.dispositions_books import Planted, Row, books_company, excess, plant_reads, year_result
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

OVERAVSKRIVNING: Row = {
  "kind": "overavskrivningar",
  "label": "Överavskrivningar",
  "description": "Skillnad mellan bokförd och skattemässig avskrivning.",
  "amount": Decimal(100_000),
  "signedAmount": Decimal(100_000),
  "lines": [
    {"account_number": "8853", "debit_amount": 100_000, "credit_amount": 0},
    {"account_number": "2153", "debit_amount": 0, "credit_amount": 100_000},
  ],
  "warnings": [],
}


@pytest.fixture
def planted(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Planted:
  """A zero result, so the builder proposes no avsättning, over 100 000 kr on 2125."""
  books = plant_reads(monkeypatch, deferred=request.node.get_closest_marker("needs_stub") is None)
  row = {"account_number": "2125", "account_name": "Periodiseringsfond 2025", "account_class": 2, "closing_debit": 0, "closing_credit": 100_000}
  books.plant(reports, "generate_trial_balance", {"rows": [row], "totalDebit": 0, "totalCredit": 100_000, "isBalanced": False})
  books.plant(reports, "generate_income_statement", {"net_result": 0})
  return books


async def build(session: AsyncSession, framework: str, entity_type: str = "aktiebolag") -> Row:
  _, company_id, period_id = await books_company(session, "2026-01-01", "2026-12-31", entity_type, framework=framework)
  return await build_dispositions_proposal(session, company_id, period_id)


def amounts(result: Row) -> dict[str, Decimal]:
  return {proposal["kind"]: proposal["amount"] for proposal in result["proposals"]}


async def test_never_proposes_uppskjuten_skatt_on_obeskattade_reserver_k3_included(session: AsyncSession, planted: Planted) -> None:
  result = await build(session, "k3")
  assert result["entityType"] == "aktiebolag"
  assert "uppskjuten_skatt" not in amounts(result)
  assert not {"8940", "2240"} & {line["account_number"] for proposal in result["proposals"] for line in proposal["lines"]}


async def test_computes_bolagsskatt_on_the_result_after_the_avsattning(session: AsyncSession, planted: Planted) -> None:
  # avsättning = 25 % of 1 000 000; bolagsskatt = 20,6 % of 750 000, not of the pre-disposition result (206 000).
  planted.answers["read_year_result"] = year_result(1_000_000)
  assert amounts(await build(session, "k2")) == {"periodiseringsfond_avsattning": 250_000, "bolagsskatt": 154_500}


async def test_includes_excess_depreciation_in_the_periodiseringsfond_and_tax_bases(session: AsyncSession, planted: Planted) -> None:
  planted.answers |= {"read_year_result": year_result(1_000_000), "calculate_overavskrivningar": excess("ready", OVERAVSKRIVNING)}
  assert amounts(await build(session, "k2")) == {"overavskrivningar": 100_000, "periodiseringsfond_avsattning": 225_000, "bolagsskatt": 139_050}


@pytest.mark.needs_stub("api.closing.deferred_tax.build_deferred_tax_proposal")
async def test_proposes_k3_deferred_tax_on_a_recognised_loss_only(session: AsyncSession, planted: Planted) -> None:
  planted.answers["read_year_result"] = year_result(-100_000)
  user_id, company_id, period_id = await books_company(session, "2026-01-01", "2026-12-31", framework="k3")
  session.add(
    DeferredTaxAssessment(
      company_id=company_id, user_id=user_id, fiscal_period_id=period_id, loss_recognised=True, loss_reason="Ny storkund från januari.", manual_items=[]
    )
  )
  await session.flush()
  result = await build_dispositions_proposal(session, company_id, period_id)
  (deferred,) = [proposal for proposal in result["proposals"] if proposal["kind"] == "uppskjuten_skatt_kap29"]
  assert deferred["amount"] == 20_600
  assert sorted(line["account_number"] for line in deferred["lines"]) == ["1370", "8940"]
  assert [item["kind"] for item in result["deferredTax"]["items"]] == ["loss_carryforward"]


# The TS's third case is a company row whose framework is null; the column is NOT NULL here, its default k2.
@pytest.mark.parametrize("entity_type", ["aktiebolag", "ekonomisk_forening"])
async def test_does_not_add_an_uppskjuten_skatt_proposal_in_a_k2_year(session: AsyncSession, planted: Planted, entity_type: str) -> None:
  result = await build(session, "k2", entity_type)
  assert result["entityType"] == entity_type
  assert "uppskjuten_skatt" not in amounts(result)
  assert "deferredTax" not in result


async def test_does_not_add_a_proposal_for_an_enskild_firma(session: AsyncSession, planted: Planted) -> None:
  result = await build(session, "k2", "enskild_firma")
  assert (result["entityType"], result["proposals"]) == ("enskild_firma", [])
