"""Port of src/lib/bokslut/pagaende-arbeten/__tests__/calculator.test.ts: the positions of pågående arbeten and the adjustment
that takes the ledger to them (K3 kapitel 23)."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.closing.contract_revenue_calculator import (
  ContractInput,
  ContractRevenueAccounts,
  ContractRevenueIssue,
  ContractRevenueResult,
  compute_contract_revenue,
  fardigstallande_position,
  successiv_position,
)
from api.closing.contract_revenue_methods import ContractRevenueMethod

D = Decimal
ACCOUNTS = ContractRevenueAccounts(revenue_adjustment="3090")


def contract(**overrides: Any) -> ContractInput:
  """A fast pris contract of 1 000 000, half done by its costs and invoiced 300 000."""
  terms = {
    "id": "c1",
    "name": "Tak Storgatan 1",
    "kind": "fast_pris",
    "uppdragsinkomst": D(1_000_000),
    "beraknade_totala_utgifter": D(800_000),
    "nedlagda_utgifter": D(400_000),
    "fakturerat": D(300_000),
    "innehallna_belopp": D(0),
    "tillforlitligt_utfall": True,
    "fardigstallandegrad_metod": "utgifter",
    "angiven_fardigstallandegrad": None,
    "ersattningsbara_utgifter": None,
    "upparbetat_lopande": None,
    "vasentligen_fullgjort": False,
  }
  return ContractInput(**terms | overrides)


def adjust(method: ContractRevenueMethod, *contracts: ContractInput, balances: Mapping[str, Decimal] | None = None) -> ContractRevenueResult:
  result = compute_contract_revenue(method, contracts, ACCOUNTS, balances or {})
  assert sum(line["debit_amount"] - line["credit_amount"] for line in result.lines) == 0
  return result


def net(result: ContractRevenueResult) -> dict[str, Decimal]:
  """What the adjustment books per account, debit positive."""
  return {line["account_number"]: line["debit_amount"] - line["credit_amount"] for line in result.lines}


class TestSuccessivVinstavrakning:
  """K3 23.18-23.27."""

  def test_recognises_income_by_the_cost_based_grade_and_shows_the_net_position_per_contract(self) -> None:
    position = successiv_position(contract())
    assert position.fardigstallandegrad_procent == 50
    assert position.upparbetad_intakt == 500_000
    assert position.netto == 200_000  # upparbetad 500 000 less fakturerat 300 000
    assert position.befarad_forlust == 0

  def test_uses_a_stated_survey_or_physical_grade_when_that_measures_the_work_better(self) -> None:
    """23.22."""
    position = successiv_position(contract(fardigstallandegrad_metod="fysisk", angiven_fardigstallandegrad=D("0.6")))
    assert position.upparbetad_intakt == 600_000

  def test_recognises_only_reimbursable_costs_when_the_outcome_is_not_reliable(self) -> None:
    """23.23."""
    position = successiv_position(contract(tillforlitligt_utfall=False, ersattningsbara_utgifter=D(350_000)))
    assert position.upparbetad_intakt == 350_000

  def test_provides_for_the_whole_expected_loss_at_once(self) -> None:
    """23.24. Revenue 1 000 000, costs 1 200 000: a loss of 200 000. At 40 % the recognised result is
    400 000 - 480 000 = -80 000, so 120 000 is provided."""
    position = successiv_position(contract(beraknade_totala_utgifter=D(1_200_000), nedlagda_utgifter=D(480_000)))
    assert (position.upparbetad_intakt, position.befarad_forlust) == (400_000, 120_000)

  def test_takes_the_value_of_work_performed_for_lopande_rakning(self) -> None:
    """23.17."""
    position = successiv_position(contract(kind="lopande_rakning", upparbetat_lopande=D(420_000)))
    assert (position.upparbetad_intakt, position.netto, position.befarad_forlust) == (420_000, 120_000, 0)

  def test_does_not_net_one_contracts_asset_against_anothers_liability_and_books_only_the_change(self) -> None:
    contracts = (contract(), contract(id="c2", name="Fasad", fakturerat=D(700_000)))  # +200 000 asset, -200 000 liability
    first = adjust("successiv", *contracts)
    assert (first.targets["1620"], first.targets["2450"]) == (200_000, -200_000)
    assert net(first) == {"1620": 200_000, "2450": -200_000}
    # The same year recomputed after the adjustment was posted: nothing to book.
    assert adjust("successiv", *contracts, balances={"1620": D(200_000), "2450": D(-200_000)}).lines == []

  def test_books_the_loss_on_6330_against_the_provision_and_keeps_the_entry_balanced(self) -> None:
    result = adjust("successiv", contract(beraknade_totala_utgifter=D(1_200_000), nedlagda_utgifter=D(480_000)))
    # 1620: 400 000 upparbetad less 300 000 fakturerat.
    assert net(result) == {"6330": 120_000, "2290": -120_000, "1620": 100_000, "3090": -100_000}

  def test_flags_a_missing_grade_and_an_estimate_below_what_is_already_spent(self) -> None:
    result = adjust("successiv", contract(fardigstallandegrad_metod="undersokning"), contract(id="c2", nedlagda_utgifter=D(900_000)))
    assert result.issues == [ContractRevenueIssue("CONTRACT_GRADE_MISSING", "c1"), ContractRevenueIssue("CONTRACT_ESTIMATE_BELOW_INCURRED", "c2")]


class TestFardigstallandemetoden:
  """K3 23.31-23.32."""

  def test_keeps_an_unfinished_contract_on_the_balance_sheet_costs_an_asset_invoices_a_liability(self) -> None:
    # 3090: the invoiced revenue leaves the result.
    assert net(adjust("fardigstallande", contract())) == {"1471": 400_000, "4970": -400_000, "2431": -300_000, "3090": 300_000}

  def test_releases_both_into_the_result_when_the_work_is_vasentligen_fullgjort(self) -> None:
    finished = contract(vasentligen_fullgjort=True, nedlagda_utgifter=D(790_000), fakturerat=D(1_000_000))
    result = adjust("fardigstallande", finished, balances={"1471": D(400_000), "2431": D(-300_000)})
    assert net(result) == {"1471": -400_000, "4970": 400_000, "2431": 300_000, "3090": -300_000}

  def test_provides_for_the_whole_expected_loss_of_an_unfinished_contract(self) -> None:
    """23.32."""
    assert fardigstallande_position(contract(beraknade_totala_utgifter=D(1_150_000))).befarad_forlust == 150_000
