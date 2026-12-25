"""Port of src/lib/bokslut/__tests__/dispositions-proposal-builder.test.ts (23 cases): the core of GET /bokslutsdispositioner and
of the MCP preview, over a company in Postgres. The reads Accounted's test mocks are planted; the calculators are the real ones
wherever its mocked bolagsskatt was only a stand-in, so an expected tax is the tax of the planted result.

The schablonintäkt cases pin what broke every pre-2025 bokslut in production: the SLR table only had 2025/2026 and the builder
consulted it unconditionally, so a räkenskapsår 2024 AB with no periodiseringsfonder at all got a generic 500."""

import re
from decimal import Decimal
from typing import Any

import pytest
from api.closing import bolagsskatt, dispositions_proposal, sarskild_loneskatt
from api.closing.dispositions_proposal import booked_tax_correction, build_dispositions_proposal, dividend_confirmation_warning
from api.closing.periodiseringsfond import SchablonintaktRateNotConfiguredError
from api.companies.entity_type import UnknownEntityTypeError
from api.reports import service as reports
from api.tests.closing.dispositions_books import Planted, Row, books_company, excess, plant_reads, snapshot, year_result
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture
def planted(monkeypatch: pytest.MonkeyPatch) -> Planted:
  books = plant_reads(monkeypatch)
  books.answers["read_year_result"] = year_result(100_000)
  books.plant(bolagsskatt, "get_booked_bolagsskatt", Decimal(0))
  books.plant(dispositions_proposal, "list_existing_periodiseringsfonder", [])
  books.plant(sarskild_loneskatt, "calculate_sarskild_loneskatt", None)
  books.plant(reports, "generate_income_statement", {"net_result": Decimal(100_000)})
  return books


def fond(opening_balance: int, **overrides: Any) -> Row:
  return {
    "account_number": "2120",
    "cohort_year": 2020,
    "balance": Decimal(opening_balance),
    "opening_balance": Decimal(opening_balance),
    "must_return_this_year": False,
    **overrides,
  }


async def build(session: AsyncSession, start: str, end: str, entity_type: str = "aktiebolag") -> Row:
  _, company_id, period_id = await books_company(session, start, end, entity_type)
  return await build_dispositions_proposal(session, company_id, period_id)


def of_kind(result: Row, kind: str) -> Row | None:
  return next((proposal for proposal in result["proposals"] if proposal["kind"] == kind), None)


def schablonintakt(result: Row) -> Any:
  tax = of_kind(result, "bolagsskatt")
  assert tax is not None
  return tax["computation"]["schablonintaktPeriodiseringsfond"]


@pytest.mark.asyncio
class TestSchablonintaktRate:
  async def test_builds_the_2024_proposal_for_an_ab_without_periodiseringsfonder(self, session: AsyncSession, planted: Planted) -> None:
    result = await build(session, "2024-01-01", "2024-12-31")
    assert result["entityType"] == "aktiebolag"
    # Inga fonder: no schablonintäkt reaches the tax base.
    assert schablonintakt(result) == 0

  async def test_builds_the_same_proposal_for_an_ekonomisk_forening(self, session: AsyncSession, planted: Planted) -> None:
    # IL 65 kap. 10 §
    result = await build(session, "2024-01-01", "2024-12-31", "ekonomisk_forening")
    assert result["entityType"] == "ekonomisk_forening"
    assert of_kind(result, "bolagsskatt") is not None

  async def test_returns_no_dispositions_for_an_ideell_forening(self, session: AsyncSession, planted: Planted) -> None:
    # INK3, income mostly tax-exempt under IL 7 kap.
    result = await build(session, "2024-01-01", "2024-12-31", "ideell_forening")
    assert (result["entityType"], result["proposals"]) == ("ideell_forening", [])
    assert "read_year_result" not in planted.calls

  async def test_does_not_consult_the_slr_table_for_a_no_fond_company_even_on_an_unmapped_year(self, session: AsyncSession, planted: Planted) -> None:
    assert (await build(session, "2019-01-01", "2019-12-31"))["entityType"] == "aktiebolag"

  async def test_folds_the_closing_year_slr_into_the_tax_base_when_fonder_carried_a_balance(self, session: AsyncSession, planted: Planted) -> None:
    planted.answers["list_existing_periodiseringsfonder"] = [fond(100_000)]
    # 100 000 × 2,62 % (SLR 2023-11-30) = 2 620 kr schablonintäkt, INK2S 4.6a.
    assert schablonintakt(await build(session, "2024-01-01", "2024-12-31")) == 2_620

  async def test_counts_a_fond_on_an_account_without_a_year_and_says_the_limit_is_unchecked(self, session: AsyncSession, planted: Planted) -> None:
    planted.answers["list_existing_periodiseringsfonder"] = [fond(100_000, account_number="2110", cohort_year=None)]
    result = await build(session, "2024-01-01", "2024-12-31")
    assert schablonintakt(result) == 2_620
    assert any("konto 2110 saknar avsättningsår" in warning for warning in result["warnings"])
    assert of_kind(result, "periodiseringsfond_ateforing") is None

  async def test_fails_closed_with_the_registry_error_when_fonder_exist_and_the_year_is_unmapped(self, session: AsyncSession, planted: Planted) -> None:
    planted.answers["list_existing_periodiseringsfonder"] = [fond(100_000)]
    with pytest.raises(SchablonintaktRateNotConfiguredError):
      await build(session, "2019-01-01", "2019-12-31")


@pytest.mark.asyncio
class TestFormsWithoutCorporateTaxDispositions:
  @pytest.mark.parametrize("entity_type", ["enskild_firma", "ideell_forening"])
  async def test_returns_no_proposals_and_computes_no_bolagsskatt(self, session: AsyncSession, planted: Planted, entity_type: str) -> None:
    # The gate is the profile capability, not the form name.
    result = await build(session, "2025-01-01", "2025-12-31", entity_type)
    assert {key: result[key] for key in ("entityType", "proposals", "netResultBefore")} == {
      "entityType": entity_type,
      "proposals": [],
      "netResultBefore": 100_000,
    }
    assert "taxAdjustments" not in result
    assert not {"read_year_result", "calculate_overavskrivningar"} & set(planted.calls)

  async def test_refuses_a_form_the_registry_does_not_know_instead_of_defaulting_it(
    self, session: AsyncSession, planted: Planted, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The table's CHECK keeps such a form out, so the read is what answers it.
    async def unknown(*_: Any) -> str:
      raise UnknownEntityTypeError("handelsbolag")

    monkeypatch.setattr(dispositions_proposal, "resolve_company_entity_type", unknown)
    with pytest.raises(UnknownEntityTypeError, match="Unknown company entity_type"):
      await build(session, "2025-01-01", "2025-12-31")


@pytest.mark.asyncio
class TestTheResultTheDeclarationReads:
  async def test_shows_the_year_before_dispositions_and_rests_the_cap_and_the_tax_on_the_year_before_tax(self, session: AsyncSession, planted: Planted) -> None:
    # 120 000 before dispositions, 15 000 of återföring booked.
    planted.answers["read_year_result"] = {"beforeDispositions": Decimal(120_000), "beforeTax": Decimal(135_000)}
    result = await build(session, "2025-01-01", "2025-12-31")
    assert result["netResultBefore"] == 120_000
    # The cap is 25 % of the base, and the bolagsskatt base is the same result after the avsättning.
    avsattning, tax = of_kind(result, "periodiseringsfond_avsattning"), of_kind(result, "bolagsskatt")
    assert avsattning is not None
    assert tax is not None
    assert avsattning["amount"] == 33_750
    assert tax["computation"]["resultBeforeTax"] == 135_000 - 33_750

  async def test_warns_when_the_booked_tax_no_longer_matches_the_base(self, session: AsyncSession, planted: Planted) -> None:
    # A stock count booked after the tax.
    planted.answers |= {"read_year_result": year_result(60_000), "get_booked_bolagsskatt": Decimal(20_600)}
    (booked,) = (await build(session, "2025-01-01", "2025-12-31"))["completedDispositions"]
    assert (booked["kind"], booked["amount"], booked["status"]) == ("bolagsskatt", 20_600, "needs_correction")

  async def test_hands_the_same_verdict_to_a_caller_that_closes_the_year_without_the_wizard(self, session: AsyncSession, planted: Planted) -> None:
    planted.answers |= {"read_year_result": year_result(60_000), "get_booked_bolagsskatt": Decimal(20_600)}
    _, company_id, period_id = await books_company(session, "2025-01-01", "2025-12-31")
    correction = await booked_tax_correction(session, company_id, period_id)
    assert correction is not None
    assert re.match(r"Bokförd skatt är 20\s600\skr", correction)

    # 60 000 less the 15 000 avsättning, 20,6 %.
    planted.answers["get_booked_bolagsskatt"] = Decimal(9_270)
    assert await booked_tax_correction(session, company_id, period_id) is None


OVERAVSKRIVNING: Row = {
  "kind": "overavskrivningar",
  "label": "Förändring av överavskrivningar",
  "description": "Överavskrivning enligt 30-regeln.",
  "amount": Decimal(10_959),
  "signedAmount": Decimal(10_959),
  "lines": [],
  "warnings": [],
}
PENDING_OVERAVSKRIVNING = {"kind": "overavskrivningar", "label": "Förändring av överavskrivningar", "resultEffect": -10_959}


def slp(amount: int) -> Row:
  return {
    "kind": "sarskild_loneskatt",
    "label": "Särskild löneskatt",
    "description": "Särskild löneskatt på pensionskostnader.",
    "amount": amount,
    "lines": [],
    "warnings": [],
  }


@pytest.mark.asyncio
class TestAZeroBolagsskattTheProposalsCause:
  """crm#1688 (accounted#180): a first AB year with a small profit, where the proposed maximum överavskrivning turns the result into
  a loss. The preview's bolagsskatt was 0 kr with nothing on screen saying why, a hand-booked tax was "wrong" against proposals not
  booked yet, and skipping the överavskrivning left no bolagsskatt card to book the tax with."""

  @pytest.fixture(autouse=True)
  def first_year(self, planted: Planted) -> None:
    planted.answers |= {
      "read_year_result": year_result("9112.36"),
      "load_tax_adjustment_snapshot": snapshot(nonDeductibleExpenses=Decimal(480)),
      "calculate_overavskrivningar": excess("ready", OVERAVSKRIVNING),
    }

  async def build(self, session: AsyncSession) -> Row:
    return await build(session, "2025-06-24", "2026-06-30")

  async def test_names_the_proposal_that_zeroes_the_tax_and_the_tax_on_the_ledger_as_it_stands(self, session: AsyncSession) -> None:
    assert (await self.build(session))["taxBasis"] == {
      "bookedResultBeforeTax": Decimal("9112.36"),
      "pending": [PENDING_OVERAVSKRIVNING],
      "taxWithProposals": 0,
      # floor10(9 112,36 + 480) = 9 590; 9 590 x 20,6 % = 1 975,54.
      "taxAsBooked": 1_976,
      "zeroedBy": [PENDING_OVERAVSKRIVNING],
    }

  async def test_names_every_proposal_that_lowers_the_result_never_an_ateforing_that_raises_it(self, session: AsyncSession, planted: Planted) -> None:
    planted.answers |= {
      "list_existing_periodiseringsfonder": [fond(1_000, must_return_this_year=True)],
      "calculate_sarskild_loneskatt": slp(500),
    }
    result = await self.build(session)
    basis = result["taxBasis"]
    assert [p["kind"] for p in basis["pending"]] == ["periodiseringsfond_ateforing", "overavskrivningar", "sarskild_loneskatt"]
    assert basis["taxWithProposals"] == 0
    assert basis["zeroedBy"] == [PENDING_OVERAVSKRIVNING, {"kind": "sarskild_loneskatt", "label": "Särskild löneskatt", "resultEffect": -500}]
    tax = of_kind(result, "bolagsskatt")
    assert tax is not None
    assert re.search(r"Förändring av överavskrivningar \(-10\s959\skr\), Särskild löneskatt \(-500\skr\)", tax["description"])
    assert "Återföring" not in tax["description"]
    # The mandatory återföring is pending, so the ledger's tax is not what skipping the överavskrivning gives: no figure, but the
    # överavskrivning can still be skipped.
    assert "Utan dem" not in tax["description"]
    assert "avmarkera dem" in tax["description"]

  async def test_offers_no_skip_when_only_a_tax_owed_zeroes_it(self, session: AsyncSession, planted: Planted) -> None:
    planted.answers |= {"calculate_overavskrivningar": excess(), "calculate_sarskild_loneskatt": slp(9_600)}
    result = await self.build(session)
    assert [p["kind"] for p in result["taxBasis"]["zeroedBy"]] == ["sarskild_loneskatt"]
    tax = of_kind(result, "bolagsskatt")
    assert tax is not None
    assert re.search(r"Särskild löneskatt \(-9\s600\skr\)", tax["description"])
    assert "Utan dem" not in tax["description"]
    assert "avmarkera" not in tax["description"]

  async def test_still_offers_the_bolagsskatt_card_so_skipping_the_overavskrivning_books_the_tax(self, session: AsyncSession) -> None:
    tax = of_kind(await self.build(session), "bolagsskatt")
    assert tax is not None
    assert tax["amount"] == 0
    assert "Förändring av överavskrivningar (-10\u00a0959\u00a0kr)" in tax["description"]
    # The tax the ledger carries without it: the amount the 0 kr hides.
    assert re.search(r"Utan dem blir skatten 1\s976\skr\.", tax["description"])
    assert "avmarkera dem" in tax["description"]
    assert not re.search("[\u2013\u2014]", tax["description"])
    # The tax math is unchanged: the card's computation is the preview's.
    assert tax["computation"]["taxAmount"] == 0

  async def test_explains_a_hand_booked_tax_with_both_figures_and_the_way_out(self, session: AsyncSession, planted: Planted) -> None:
    planted.answers["get_booked_bolagsskatt"] = Decimal(2_431)
    result = await self.build(session)
    assert of_kind(result, "bolagsskatt") is None
    (booked,) = result["completedDispositions"]
    assert (booked["kind"], booked["status"]) == ("bolagsskatt", "needs_correction")
    (warning,) = booked["warnings"]
    for part in (
      "Bokförd skatt är 2\u00a0431\u00a0kr",
      "skatten blir 0\u00a0kr om de föreslagna dispositionerna bokförs",
      "Förändring av överavskrivningar (-10\u00a0959\u00a0kr)",
      "Utan dem blir skatten 1\u00a0976\u00a0kr",
      "Storna verifikationen med den bokförda skatten",
    ):
      assert part in warning
    assert not re.search("[\u2013\u2014]", warning)

  async def test_offers_no_bolagsskatt_card_in_a_loss_year_where_nothing_carries_tax(self, session: AsyncSession, planted: Planted) -> None:
    planted.answers["read_year_result"] = year_result(-5_000)
    result = await self.build(session)
    assert of_kind(result, "bolagsskatt") is None
    # The ledger carries no tax, so no proposal is what zeroes it.
    assert (result["taxBasis"]["taxAsBooked"], result["taxBasis"]["zeroedBy"]) == (0, [])

  async def test_keeps_the_plain_bolagsskatt_card_when_the_tax_stays_above_0_kr(self, session: AsyncSession, planted: Planted) -> None:
    planted.answers["read_year_result"] = year_result(100_000)
    result = await self.build(session)
    tax = of_kind(result, "bolagsskatt")
    assert tax is not None
    assert tax["amount"] > 0
    assert "avmarkera" not in tax["description"]
    # Lowered, not zeroed: the pending list still carries the överavskrivning.
    assert "overavskrivningar" in [p["kind"] for p in result["taxBasis"]["pending"]]
    assert result["taxBasis"]["zeroedBy"] == []


def dividend(included: bool) -> Row:
  return {
    "sourceKey": "account:8210",
    "source": "detected",
    "adjustmentType": "non_taxable_income",
    "description": "Utdelningar på andelar i andra företag, skattefri om andelarna är näringsbetingade",
    "accountNumber": "8210",
    "amount": Decimal(100_000),
    "included": included,
    "needsConfirmation": True,
  }


def manual_non_taxable(amount: int) -> Row:
  return {
    "sourceKey": "manual:non_taxable_income",
    "source": "manual",
    "adjustmentType": "non_taxable_income",
    "description": "Ej skattepliktiga intäkter",
    "accountNumber": None,
    "amount": Decimal(amount),
    "included": amount > 0,
  }


def dividends(*items: Row, deficit: int = 0) -> Row:
  non_taxable = sum((item["amount"] for item in items if item["included"]), Decimal(0))
  return snapshot(items=list(items), nonTaxableIncome=non_taxable, deficitCarryforward=Decimal(deficit))


class TestDividendsOnShares:
  """crm#1726: a holding AB whose result is a dividend on 8210. The dividend is taxed until the user confirms the shares are
  näringsbetingade, and the proposal says so; once confirmed (with the prior year's underskott), a tax base at or below zero gets
  neither a periodiseringsfond nor bolagsskatt."""

  def test_asks_about_an_unconfirmed_dividend_and_names_the_account_and_the_rule(self) -> None:
    warning = dividend_confirmation_warning(dividends(dividend(False)))
    assert warning is not None
    assert all(part in warning for part in ("konto 8210", "IL 24 kap. 35 §", "Skattemässiga justeringar"))

  def test_stays_silent_once_the_dividend_is_confirmed_or_typed_in_by_hand(self) -> None:
    assert dividend_confirmation_warning(dividends(dividend(True))) is None
    assert dividend_confirmation_warning(dividends(dividend(False), manual_non_taxable(100_000))) is None
    assert dividend_confirmation_warning(dividends(dividend(False), manual_non_taxable(40_000))) is not None
    assert dividend_confirmation_warning(dividends()) is None

  @pytest.mark.asyncio
  async def test_puts_the_question_in_the_proposal_while_the_dividend_is_still_taxed(self, session: AsyncSession, planted: Planted) -> None:
    planted.answers["load_tax_adjustment_snapshot"] = dividends(dividend(False))
    result = await build(session, "2025-01-01", "2025-12-31")
    assert any("konto 8210" in warning for warning in result["warnings"])
    # Unconfirmed, the proposal is unchanged: the dividend is in the base.
    avsattning = of_kind(result, "periodiseringsfond_avsattning")
    assert avsattning is not None
    assert avsattning["amount"] == 25_000

  @pytest.mark.asyncio
  async def test_proposes_neither_periodiseringsfond_nor_bolagsskatt_when_the_confirmed_base_is_below_zero(
    self, session: AsyncSession, planted: Planted
  ) -> None:
    planted.answers |= {"read_year_result": year_result(98_000), "load_tax_adjustment_snapshot": dividends(dividend(True), deficit=2_000)}
    result = await build(session, "2025-01-01", "2025-12-31")
    assert not any("konto 8210" in warning for warning in result["warnings"])
    assert not {"periodiseringsfond_avsattning", "bolagsskatt"} & {proposal["kind"] for proposal in result["proposals"]}
    assert result["taxBasis"]["taxAsBooked"] == 0
