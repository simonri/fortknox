"""Port of src/lib/reports/__tests__/cross-surface-agreement.test.ts: what the surfaces say of one closed räkenskapsår, against each
other.

Two families, which differ until Accounted's #1051 stage 2: the statutory one (INK2R, the K2 årsredovisning) reports årets resultat
after bokslutsdispositioner and skatt, the operational one (resultaträkning, resultatrapport) the result before them. Within a family
the figures are identical, but for a booked omföring through 8990-8999 (#2455): the resultatrapport lists the account and reads 0,
the resultaträkning always computes the result."""

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.annual_report.ixbrl.k2_mapper import map_trial_balances_to_k2
from api.annual_report.trial_balance import TrialBalancePair
from api.reports.income_statement import generate_income_statement
from api.reports.resultatrapport import generate_resultatrapport
from api.reports.trial_balance import generate_trial_balance
from api.tax.ink2.engine import generate_ink2_declaration
from api.tests.reports import closed_year
from api.tests.reports.conftest import Books

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("no_tax_adjustments")]

BEFORE_BOKSLUT = Decimal(closed_year.RESULT_AFTER_FINANCIAL)


@pytest_asyncio.fixture
async def year(books: Books) -> UUID:
  return await closed_year.book_closed_year(books)


async def ink2_of(books: Books, year: UUID) -> Any:
  return await generate_ink2_declaration(books.session, books.company_id, year)


async def k2_of(books: Books, year: UUID) -> Any:
  full, before = [(await generate_trial_balance(books.session, books.company_id, year, closing_entry=mode))["rows"] for mode in ("include", "exclude-final")]
  return map_trial_balances_to_k2(TrialBalancePair(full, before), None)


async def operational(books: Books, year: UUID) -> tuple[dict[str, Any], dict[str, Any]]:
  """The resultaträkning and the resultatrapport."""
  return (
    await generate_income_statement(books.session, books.company_id, year),
    await generate_resultatrapport(books.session, books.company_id, year),
  )


class TestStatutorySurfaces:
  async def test_ink2r_and_the_k2_arsredovisning_report_the_same_arets_resultat(self, books: Books, year: UUID) -> None:
    ink2, k2 = await ink2_of(books, year), await k2_of(books, year)
    assert ink2["ink2r"]["7450"] == k2.totals.arets_resultat.current == closed_year.NET_RESULT

  async def test_both_put_it_in_fritt_eget_kapital_through_2099(self, books: Books, year: UUID) -> None:
    ink2, k2 = await ink2_of(books, year), await k2_of(books, year)
    assert ink2["ink2r"]["7302"] == k2.totals.fritt_eget_kapital.current == closed_year.NET_RESULT

  async def test_both_reclassify_the_credit_skattekonto_into_skatteskulder(self, books: Books, year: UUID) -> None:
    ink2, k2 = await ink2_of(books, year), await k2_of(books, year)
    # 2512 - 2518 = 10 000, plus 1630's reclassified credit of 20 000.
    assert ink2["ink2r"]["7368"] == k2.br["Skatteskulder"].current == 10_000 + closed_year.TAX_ACCOUNT_CREDIT

  async def test_both_reclassify_the_input_vat_debit_into_ovriga_fordringar(self, books: Books, year: UUID) -> None:
    ink2, k2 = await ink2_of(books, year), await k2_of(books, year)
    assert ink2["ink2r"]["7261"] == k2.br["OvrigaFordringarKortfristiga"].current == closed_year.INPUT_VAT_DEBIT

  async def test_both_balance(self, books: Books, year: UUID) -> None:
    ink2, k2 = await ink2_of(books, year), await k2_of(books, year)
    totals = [ink2["totals"]["totalAssets"], ink2["totals"]["totalEquityLiabilities"], k2.totals.tillgangar.current, k2.totals.eget_kapital_skulder.current]
    assert len(set(totals)) == 1


class TestOperationalSurfaces:
  async def test_resultatrakning_and_resultatrapport_report_the_same_result(self, books: Books, year: UUID) -> None:
    statement, rapport = await operational(books, year)
    assert statement["net_result"] == rapport["net_result_current"] == BEFORE_BOKSLUT

  @pytest.mark.parametrize("account", ["8999", "8990"])
  async def test_they_differ_by_exactly_a_booked_omforing(self, books: Books, year: UUID, account: str) -> None:
    """#2455, the one deliberate gap: D 8990-8999 / K 2099 booked by hand or by an import."""
    await books.verifikat("2025-12-30", (account, BEFORE_BOKSLUT, 0), ("2099", 0, BEFORE_BOKSLUT), fiscal_period_id=year)
    statement, rapport = await operational(books, year)
    assert statement["net_result"] == BEFORE_BOKSLUT
    listed = {row["account_number"]: row["current_period"] for group in rapport["groups"] for row in group["rows"]}
    assert (listed[account], rapport["net_result_current"]) == (-BEFORE_BOKSLUT, 0)

  async def test_the_revenue_is_the_statutory_familys(self, books: Books, year: UUID) -> None:
    statement, _ = await operational(books, year)
    assert statement["total_revenue"] == (await ink2_of(books, year))["ink2r"]["7410"]


async def test_the_gap_between_the_families_is_the_dispositions_and_the_tax(books: Books, year: UUID) -> None:
  statement, _ = await operational(books, year)
  ink2r = (await ink2_of(books, year))["ink2r"]
  # 100 000 periodiseringsfond + 60 000 skatt.
  assert statement["net_result"] - ink2r["7450"] == ink2r["7525"] + ink2r["7528"] == 160_000
