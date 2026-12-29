"""Port of src/lib/bolaget/owner-tax/__tests__/k10-math.test.ts (9): the K10 underlag under the 3:12 rules from inkomstår 2026 (IL 57 kap.
after SFS 2025:1361), worked through with the figures of the swedish-tax-planning skill: grundbelopp 4 x 80 600 = 322 400 kr, the
lönebaserat utrymme 50 % x (ägarandel x löneunderlag - 8 x 80 600), capped at 50 x own cash pay, interest (omkostnadsbelopp - 100 000) x
(2.55 % + 9 pp) = 11.55 %, sparat utdelningsutrymme carried without uplift, and the takbelopp 90 x 83 400 = 7 506 000 kr."""

from decimal import Decimal
from typing import Any

from api.corporate.owner_tax.k10_math import K10LineKey, K10Result, compute_k10
from api.corporate.owner_tax.k10_parameters import K10Parameters, k10_parameters, supported_k10_years


def k10(*, payroll: int = 0, own_pay: int = 0, cost: int = 25_000, saved: int = 0, dividend: int = 0, shares: int = 1_000, basic: bool = True) -> K10Result:
  params = k10_parameters(2026)
  assert params is not None

  def figure(amount: int, source: Any) -> Any:
    return {"amount": Decimal(amount), "source": source, "detail_sv": ""}

  return compute_k10(
    {
      "params": params,
      "shares_at_start": shares,
      "total_shares_at_start": 1_000,
      "uses_basic_amount": basic,
      "payroll_base": figure(payroll, "payroll"),
      "own_pay": figure(own_pay, "payroll"),
      "cost_basis": figure(cost, "register"),
      "saved_dividend_space": figure(saved, "owner"),
      "dividend": figure(dividend, "ledger"),
    }
  )


def line(result: K10Result, key: K10LineKey) -> Any:
  return next(entry for entry in result["lines"] if entry["key"] == key)


def amount(result: K10Result, key: K10LineKey) -> Decimal:
  found: Decimal = line(result, key)["amount"]
  return found


def test_holds_the_published_2026_figures_and_nothing_before_the_reform() -> None:
  assert k10_parameters(2026) == K10Parameters(2026, Decimal(80_600), Decimal(83_400), Decimal("2.55"))
  assert (k10_parameters(2025), k10_parameters(2027), supported_k10_years()) == (None, None, [2026])


def test_one_owner_of_every_share_grundbelopp_lonebaserat_utrymme_no_interest_below_100_000_kr() -> None:
  r = k10(payroll=1_500_000, own_pay=600_000)
  assert amount(r, "ownership_share") == 100
  assert (amount(r, "basic_amount_company"), r["basic_amount"], amount(r, "payroll_deduction")) == (322_400, 322_400, 644_800)
  # 50 % x (1 500 000 - 644 800) = 427 600, far under 50 x 600 000.
  assert (r["wage_space"], amount(r, "own_pay_cap")) == (427_600, 30_000_000)
  assert (amount(r, "interest_rate"), r["capital_interest"]) == (Decimal("11.55"), 0)
  assert (r["annual_limit"], r["total_limit"], r["saved_space_carried_forward"]) == (750_000, 750_000, 750_000)
  # Every line names where it comes from.
  assert all(entry["source"] and isinstance(entry["detail_sv"], str) for entry in r["lines"])


def test_two_owners_each_get_their_share_and_no_own_pay_caps_the_lonebaserat_utrymme_at_0() -> None:
  anna = k10(shares=600, payroll=3_000_000, own_pay=700_000, cost=300_000)
  bo = k10(shares=400, payroll=3_000_000, cost=15_000)
  assert (anna["basic_amount"], bo["basic_amount"]) == (193_440, 128_960)
  # 50 % x (0.6 x 3 000 000 - 644 800) = 577 600.
  assert anna["wage_space"] == 577_600
  # 50 % x (0.4 x 3 000 000 - 644 800) = 277 600 before the cap; 50 x 0 = 0.
  assert (amount(bo, "wage_space_before_cap"), bo["wage_space"]) == (277_600, 0)
  # (300 000 - 100 000) x 11.55 % = 23 100.
  assert anna["capital_interest"] == 23_100
  assert (anna["annual_limit"], bo["annual_limit"]) == (794_140, 128_960)


def test_the_8_ibb_deduction_leaves_nothing_for_a_small_share_of_a_small_loneunderlag() -> None:
  r = k10(shares=100, payroll=1_000_000, own_pay=500_000)
  assert (amount(r, "payroll_owner_share"), r["wage_space"]) == (100_000, 0)


def test_a_dividend_above_the_gransbelopp_two_thirds_of_the_part_within_in_kapital_the_rest_as_tjanst() -> None:
  r = k10(dividend=1_000_000)
  assert (r["total_limit"], r["dividend_within_limit"]) == (322_400, 322_400)
  assert amount(r, "dividend_capital_taxable") == Decimal("214933.33")
  assert (r["dividend_service"], r["dividend_above_ceiling"], r["saved_space_carried_forward"]) == (677_600, 0, 0)


def test_dividend_above_the_takbelopp_of_90_ibb_goes_back_to_kapital() -> None:
  r = k10(dividend=8_000_000)
  assert (r["dividend_service"], r["dividend_above_ceiling"]) == (7_506_000, 171_600)


def test_sparat_utdelningsutrymme_is_carried_forward_without_uplift() -> None:
  r = k10(saved=100_000, dividend=50_000)
  assert amount(r, "saved_space_brought_forward") == 100_000
  assert (r["total_limit"], r["dividend_within_limit"], r["saved_space_carried_forward"]) == (422_400, 50_000, 372_400)


def test_no_grundbelopp_when_the_owner_uses_it_in_another_company() -> None:
  r = k10(basic=False)
  assert (r["basic_amount"], line(r, "basic_amount")["source"]) == (0, "owner")


def test_an_owner_with_no_shares_at_the_start_of_the_year_has_no_gransbelopp_of_their_own() -> None:
  r = k10(shares=0, payroll=2_000_000, own_pay=600_000, dividend=10_000)
  assert (r["basic_amount"], r["wage_space"], r["dividend_service"]) == (0, 0, 10_000)
