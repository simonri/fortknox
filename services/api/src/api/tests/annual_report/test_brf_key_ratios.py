"""The bostadsrättsförening's key ratios (src/lib/bokslut/brf/__tests__/key-ratios.test.ts): the K3 kapitel 38 examples."""

from decimal import Decimal
from typing import Any

from api.annual_report.brf.key_ratios import BrfKeyRatioYearInput, build_brf_key_ratio_table, compute_brf_key_ratios, ledger_facts_for_key_ratios
from api.common.shared_types import TrialBalanceRow


def year(**overrides: Any) -> BrfKeyRatioYearInput:
  stated: BrfKeyRatioYearInput = {
    "period_end": "2026-12-31",
    "arsavgifter": 0,
    "rorelseintakter": 0,
    "rantebarande_skulder": 0,
    "energikostnader": {"varme": 0, "el": 0, "vatten": 0},
    "arets_resultat": 0,
    "avskrivningar": 0,
    "utrangeringar": 0,
    "planerat_underhall": 0,
    "ej_normal_verksamhet": {"intakter": 0, "kostnader": 0},
    "kvm_bostadsratt": 0,
    "kvm_hyresratt": 0,
  }
  return stated | overrides  # type: ignore[return-value]


class TestTheKapitel38Examples:
  def test_arsavgift_per_kvm_upplaten_med_bostadsratt(self) -> None:
    # 38.6: the varmvatten fee by consumption is in the årsavgift; internet and parking are not.
    ratios = compute_brf_key_ratios(year(arsavgifter=7_500_000 + 250_000, kvm_bostadsratt=12_500))
    assert ratios["arsavgift_per_kvm_bostadsratt"] == 620

  def test_skuldsattning_per_kvm_and_per_kvm_upplaten_med_bostadsratt(self) -> None:
    ratios = compute_brf_key_ratios(year(rantebarande_skulder=100_000_000, kvm_bostadsratt=12_500, kvm_hyresratt=300 + 2_000))
    # 38.7: 6 757 kr/kvm in the example, which rounds to whole kronor.
    assert (ratios["skuldsattning_per_kvm"], ratios["skuldsattning_per_kvm_bostadsratt"]) == (Decimal("6756.76"), 8000)

  def test_sparande_per_kvm(self) -> None:
    stated = year(arets_resultat=700_000, avskrivningar=5_000_000, planerat_underhall=1_350_000, kvm_bostadsratt=11_200, kvm_hyresratt=300 + 1_000)
    ratios = compute_brf_key_ratios(stated)
    assert (ratios["justerat_resultat"], ratios["sparande_per_kvm"]) == (7_050_000, 564)

  def test_adds_back_vasentliga_kostnader_and_deducts_vasentliga_intakter_outside_the_normal_activity(self) -> None:
    abnormal = {"intakter": 50_000, "kostnader": 10_000}
    ratios = compute_brf_key_ratios(year(arets_resultat=100_000, utrangeringar=20_000, ej_normal_verksamhet=abnormal, kvm_bostadsratt=1_000))
    assert (ratios["justerat_resultat"], ratios["sparande_per_kvm"]) == (80_000, 80)

  def test_rantekanslighet(self) -> None:
    assert compute_brf_key_ratios(year(rantebarande_skulder=100_000_000, arsavgifter=7_750_000))["rantekanslighet"] == Decimal("12.9")

  def test_energikostnad_per_kvm_and_arsavgifternas_andel(self) -> None:
    energy = {"varme": 600_000, "el": 250_000, "vatten": 150_000}
    ratios = compute_brf_key_ratios(year(energikostnader=energy, kvm_bostadsratt=9_000, kvm_hyresratt=1_000, arsavgifter=4_000_000, rorelseintakter=5_000_000))
    assert (ratios["energikostnad_per_kvm"], ratios["arsavgifternas_andel_av_rorelseintakter"]) == (100, 80)

  def test_answers_none_instead_of_dividing_by_zero(self) -> None:
    ratios = compute_brf_key_ratios(year())
    assert ratios["arsavgift_per_kvm_bostadsratt"] is None
    assert ratios["rantekanslighet"] is None
    assert ratios["arsavgifternas_andel_av_rorelseintakter"] is None


def test_the_table_keeps_the_four_newest_years_and_flags_a_shorter_history_and_missing_facts() -> None:
  table = build_brf_key_ratio_table(year(period_end=f"{y}-12-31", arsavgifter=1, rorelseintakter=1, kvm_bostadsratt=1) for y in range(2022, 2027))
  assert [ratios["period_end"] for ratios in table["years"]] == ["2026-12-31", "2025-12-31", "2024-12-31", "2023-12-31"]
  assert table["issues"] == []
  assert [issue["code"] for issue in build_brf_key_ratio_table([year()])["issues"]] == [
    "BRF_KEY_RATIOS_FEWER_THAN_FOUR_YEARS",
    "BRF_KEY_RATIOS_NO_AREA",
    "BRF_KEY_RATIOS_NO_ARSAVGIFTER",
    "BRF_KEY_RATIOS_NO_RORELSEINTAKTER",
  ]


def row(account: str, debit: int, credit: int, owed: int = 0) -> TrialBalanceRow:
  zero = Decimal(0)
  return {
    "account_number": account,
    "account_name": account,
    "account_class": int(account[0]),
    "opening_debit": zero,
    "opening_credit": zero,
    "period_debit": Decimal(debit),
    "period_credit": Decimal(credit),
    "closing_debit": zero,
    "closing_credit": Decimal(owed),
  }


def test_reads_the_mapped_accounts_interest_bearing_debt_by_default_and_the_result_before_the_resultatavslut() -> None:
  facts = ledger_facts_for_key_ratios(
    [
      row("3010", 0, 4_000_000),
      row("3020", 0, 600_000),
      row("4610", 500_000, 0),
      row("4620", 200_000, 0),
      row("4630", 100_000, 0),
      row("5170", 300_000, 0),
      row("7820", 900_000, 0),
      row("8410", 1_000_000, 0),
      row("8999", 1_600_000, 0),
      row("2351", 0, 0, 40_000_000),
      row("2417", 0, 0, 2_000_000),
      row("2440", 0, 0, 150_000),
    ],
    {
      "arsavgifter": ["3010"],
      "energi": {"varme": ["4610"], "el": ["4620"], "vatten": ["4630"]},
      "planerat_underhall": ["5170"],
      "utrangeringar": [],
    },
  )
  assert facts == {
    "arsavgifter": 4_000_000,
    "rorelseintakter": 4_600_000,
    "energikostnader": {"varme": 500_000, "el": 200_000, "vatten": 100_000},
    "planerat_underhall": 300_000,
    "avskrivningar": 900_000,
    "utrangeringar": 0,
    "rantebarande_skulder": 42_000_000,
    "arets_resultat": 1_600_000,
  }
