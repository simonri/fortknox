"""Accounted's src/lib/__tests__/whole-krona-drift.test.ts (#2597): a whole-krona floor or truncation applied to a
sum of doubles that landed just under an integer. Same scenarios and expected values. The subjects are reports'
sruAmount and closing's egenavgifter, periodiseringsfond and bolagsskatt calculators (wave 4), so every case waits
on its stub. The sums are computed in doubles, as the TS computed them. At f55bc8614 calculateBolagsskatt is pure and
sync over `{result_before_tax, manual_adjustments}`, and egenavgifter takes R42 already summed (+ R40 - R41); closing's
stub still carries the previous pin's async signature (FOLLOWUPS)."""

from typing import Any

import pytest


def sru_amount(amount: float) -> str:
  from api.reports.service import sru_amount as subject

  return subject(amount)


def egenavgifter(**input_: Any) -> dict[str, Any]:
  from api.closing.service import calculate_egenavgifter

  return calculate_egenavgifter(input_)


def avsattning(**input_: Any) -> dict[str, Any] | None:
  from api.closing.service import propose_avsattning

  return propose_avsattning(input_)


def bolagsskatt(**input_: Any) -> dict[str, Any]:
  from api.closing.service import calculate_bolagsskatt

  return calculate_bolagsskatt(input_)  # type: ignore[call-arg,return-value]


class TestWholeKronaDrift:
  @pytest.mark.needs_stub("api.reports.service.sru_amount")
  @pytest.mark.parametrize(
    ("total", "expected"),
    [(1.57 + 0.43, "2"), (1033.54 + 1203.03 + 259.43, "2496"), (1668.37 + 210.04 + 132.59, "2011"), (1686 + 1275.82 + 688.18, "3650")],
  )
  def test_formats_the_drifting_sru_sum_as_whole_kronor(self, total: float, expected: str) -> None:
    assert sru_amount(total) == expected
    assert sru_amount(-total) == f"-{expected}"

  @pytest.mark.needs_stub("api.reports.service.sru_amount")
  @pytest.mark.parametrize(
    ("amount", "expected"),
    [(0.0, "0"), (-0.0, "0"), (2496.0, "2496"), (-2496.0, "-2496"), (2495.99, "2495"), (-2495.99, "-2495"), (0.99, "0"), (-0.99, "0")],
  )
  def test_drops_genuine_ore_and_normalizes_zero(self, amount: float, expected: str) -> None:
    assert sru_amount(amount) == expected

  @pytest.mark.needs_stub("api.closing.service.calculate_egenavgifter")
  @pytest.mark.parametrize(
    ("surplus", "prior_schablon", "prior_actual", "net", "expected"),
    [(10209.31, 1854.55, 43.86, 12020, 3005), (4721.11, 1915.69, 1804.80, 4832, 1208), (3507.45, 466.53, 421.98, 3552, 888)],
  )
  def test_keeps_r43_for_the_net_surplus(self, surplus: float, prior_schablon: float, prior_actual: float, net: int, expected: int) -> None:
    # R42 as a caller sums it (+ R40 - R41), in doubles.
    result = egenavgifter(surplus_before_egenavgifter=surplus + prior_schablon - prior_actual)
    assert result["ne_ruta"] == "R43"
    assert result["amount"] == expected
    assert result["computation"]["netSurplusForSchablon"] == net
    assert result["computation"]["schablonavdrag"] == expected

  @pytest.mark.needs_stub("api.closing.service.calculate_egenavgifter")
  @pytest.mark.parametrize(("category", "expected"), [("pensioner", 1202), ("passive", 2404)])
  def test_keeps_the_category_schablonavdrag(self, category: str, expected: int) -> None:
    result = egenavgifter(surplus_before_egenavgifter=10209.31 + 1854.55 - 43.86, category=category)
    assert result["amount"] == expected

  @pytest.mark.needs_stub("api.closing.service.calculate_egenavgifter")
  @pytest.mark.parametrize(("surplus", "expected"), [(12020.0, 3005), (12019.99, 3004), (0.0, 0), (-12020.0, 0)])
  def test_preserves_the_deduction_for_the_surplus(self, surplus: float, expected: int) -> None:
    assert egenavgifter(surplus_before_egenavgifter=surplus)["amount"] == expected

  @pytest.mark.needs_stub("api.closing.service.propose_avsattning")
  def test_bases_the_periodiseringsfond_cap_on_the_krona_the_result_reaches(self) -> None:
    proposal = avsattning(skattemassigt_resultat_before_avsattning=88027.9999999999854, desired_amount=999_999, fiscal_year=2026)
    assert proposal is not None
    assert proposal["amount"] == 22007

  @pytest.mark.needs_stub("api.closing.service.propose_avsattning")
  def test_counts_the_full_already_provisioned_amount_against_the_cap(self) -> None:
    proposal = avsattning(skattemassigt_resultat_before_avsattning=10_000, already_provisioned=1033.54 + 1203.03 + 259.43, fiscal_year=2026)
    assert proposal is not None
    assert proposal["amount"] == 4
    assert proposal["computation"]["alreadyProvisioned"] == 2496
    assert proposal["computation"]["maxAmount"] == 2500

  @pytest.mark.needs_stub("api.closing.service.calculate_bolagsskatt")
  def test_does_not_clamp_the_bolagsskatt_base_a_whole_ten_too_low(self) -> None:
    proposal = bolagsskatt(
      result_before_tax=715.21,
      manual_adjustments={"non_deductible_expenses": 19_196.29 + 1_515.44, "schablonintakt_periodiseringsfond": 19_658.68, "other": 15_024.38},
    )
    assert proposal["computation"]["taxableResultClamped"] == 56_110
    assert proposal["amount"] == 11_559
    lines = proposal["lines"]
    assert len(lines) == 2
    assert (lines[0]["account_number"], lines[0]["debit_amount"], lines[0]["credit_amount"]) == ("8910", 11_559, 0)
    assert (lines[1]["account_number"], lines[1]["debit_amount"], lines[1]["credit_amount"]) == ("2512", 0, 11_559)

  @pytest.mark.needs_stub("api.closing.service.calculate_bolagsskatt")
  @pytest.mark.parametrize(
    ("result", "base", "tax"),
    [(56_110.0, 56_110, 11_559), (56_109.99, 56_100, 11_557), (56_119.99, 56_110, 11_559), (0.0, 0, 0), (-56_110.0, 0, 0)],
  )
  def test_preserves_tax_on_a_non_drifting_result(self, result: float, base: int, tax: int) -> None:
    proposal = bolagsskatt(result_before_tax=result)
    assert proposal["computation"]["taxableResult"] == result
    assert proposal["computation"]["taxableResultClamped"] == base
    assert proposal["amount"] == tax
