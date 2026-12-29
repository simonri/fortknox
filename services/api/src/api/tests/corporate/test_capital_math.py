"""Port of src/lib/bolaget/capital/__tests__/capital-math.test.ts (15), with check_party_ref's own rules (people.test.ts belongs
to corporate.api.04): the dividend split, the fåmansföretag derivation and the lines of every capital verifikat."""

from decimal import Decimal
from typing import Any

import pytest
from api.annual_report.dividend_equity import dividend_exceeds_free_equity
from api.corporate.capital.dividend_math import split_dividend
from api.corporate.capital.famans import derive_famansforetag
from api.corporate.capital.postings import (
  CapitalLine,
  contribution_lines,
  contribution_repayment_lines,
  dividend_decision_lines,
  dividend_payout_lines,
  fondemission_lines,
  lines_balance,
  minskning_lines,
  nyemission_payment_lines,
  nyemission_registration_lines,
)
from api.corporate.capital.types import minskning_target_account
from api.corporate.people import PartyRef, PartyRefError, check_party_ref

A = "class-a"
B = "class-b"
D = Decimal


def holder(party_id: str, a: int, b: int = 0) -> dict[str, Any]:
  by_class = [{"share_class_id": A, "code": "A", "shares": a}]
  if b > 0:
    by_class.append({"share_class_id": B, "code": "B", "shares": b})
  return {"party_id": party_id, "by_class": by_class}


def amounts(lines: list[CapitalLine]) -> list[tuple[str, Decimal, Decimal]]:
  return [(line["account_number"], line["debit_amount"], line["credit_amount"]) for line in lines]


class TestSplitDividend:
  def test_pays_amount_per_share_times_shares_and_the_total_is_the_sum_to_the_ore(self) -> None:
    split = split_dividend([holder("p1", 600), holder("p2", 400)], {"kind": "per_share", "amount_per_share": D("12.345")}, None)
    assert split["rows"] == [
      {"party_id": "p1", "share_count": 600, "amount": 7407, "by_class": [{"share_class_id": A, "code": "A", "shares": 600}]},
      {"party_id": "p2", "share_count": 400, "amount": 4938, "by_class": [{"share_class_id": A, "code": "A", "shares": 400}]},
    ]
    assert (split["total"], split["total_shares"], split["amount_per_share"]) == (12345, 1000, D("12.345"))

  def test_splits_a_total_by_largest_remainder_so_the_parts_always_sum_to_the_total(self) -> None:
    split = split_dividend([holder("p1", 1), holder("p2", 1), holder("p3", 1)], {"kind": "total", "total": D(100)}, None)
    assert [r["amount"] for r in split["rows"]] == [D("33.34"), D("33.33"), D("33.33")]
    assert sum(r["amount"] for r in split["rows"]) == split["total"] == 100

  def test_gives_the_leftover_ore_to_the_largest_fractions_ties_to_the_larger_holding_then_party_id(self) -> None:
    # 10 öre over 3 holders of 1, 1 and 2 shares: exact parts 2.5, 2.5 and 5 öre.
    split = split_dividend([holder("p2", 1), holder("p1", 1), holder("p3", 2)], {"kind": "total", "total": D("0.1")}, None)
    assert {r["party_id"]: r["amount"] for r in split["rows"]} == {"p1": D("0.03"), "p2": D("0.02"), "p3": D("0.05")}

  def test_a_tied_fraction_goes_to_the_larger_holding(self) -> None:
    """No TS case for the middle tie-break: 2 öre over 1 and 3 shares are 0.5 and 1.5."""
    split = split_dividend([holder("p1", 1), holder("p2", 3)], {"kind": "total", "total": D("0.02")}, None)
    assert [(r["party_id"], r["amount"]) for r in split["rows"]] == [("p2", D("0.02"))]

  def test_counts_only_the_classes_the_dividend_covers(self) -> None:
    split = split_dividend([holder("p1", 100, 900), holder("p2", 0, 100)], {"kind": "per_share", "amount_per_share": D(1)}, [A])
    assert split["rows"] == [{"party_id": "p1", "share_count": 100, "amount": 100, "by_class": [{"share_class_id": A, "code": "A", "shares": 100}]}]

  def test_answers_nothing_for_an_empty_register(self) -> None:
    assert split_dividend([], {"kind": "total", "total": D(1000)}, None) == {"total": 0, "total_shares": 0, "amount_per_share": None, "rows": []}

  def test_keeps_large_totals_exact(self) -> None:
    split = split_dividend([holder("p1", 333_333), holder("p2", 666_667)], {"kind": "total", "total": D("9999999.99")}, None)
    assert sum(r["amount"] for r in split["rows"]) == D("9999999.99")


class TestDividendExceedsFreeEquity:
  def test_compares_in_whole_ore(self) -> None:
    assert not dividend_exceeds_free_equity(100_000, 100_000)
    assert dividend_exceeds_free_equity(D("100000.01"), 100_000)
    assert not dividend_exceeds_free_equity(0.1 + 0.2, 0.3)
    assert not dividend_exceeds_free_equity(0, -5)
    assert dividend_exceeds_free_equity(1, -5)


def voters(prefix: str, count: int, votes: int) -> list[dict[str, Any]]:
  return [{"party_id": f"{prefix}{i}", "votes": votes} for i in range(count)]


class TestDeriveFamansforetag:
  def test_is_a_famansforetag_when_four_or_fewer_holders_have_more_than_half_of_the_votes(self) -> None:
    assert derive_famansforetag([{"party_id": "a", "votes": 1000}])["derived"]
    many = voters("p", 10, 100)
    assert derive_famansforetag(many) == {"derived": False, "top_four_votes_pct": 40, "holders": 10}
    assert derive_famansforetag([*many, {"party_id": "big", "votes": 2000}])["derived"]

  def test_is_not_one_at_exactly_half(self) -> None:
    assert not derive_famansforetag([*voters("a", 4, 25), *voters("b", 4, 25)])["derived"]

  def test_answers_no_for_an_empty_register(self) -> None:
    assert not derive_famansforetag([])["derived"]


class TestCapitalPostings:
  @pytest.mark.parametrize(
    "lines",
    [
      pytest.param(dividend_decision_lines("2098", D("12345.67")), id="dividend decision from 2098"),
      pytest.param(dividend_decision_lines("2091", D("0.01")), id="dividend decision from 2091"),
      pytest.param(dividend_payout_lines("1930", D("12345.67")), id="dividend payout"),
      pytest.param(contribution_lines("1930", 50_000, conditional=False), id="ovillkorat tillskott"),
      pytest.param(contribution_lines("1685", 50_000, conditional=True), id="villkorat tillskott promised"),
      pytest.param(contribution_repayment_lines("1930", 10_000), id="repayment of a villkorat tillskott"),
      pytest.param(nyemission_payment_lines("1930", 2_500, 97_500), id="nyemission payment with överkurs"),
      pytest.param(nyemission_payment_lines("1930", 2_500, 0), id="nyemission payment at kvotvärde"),
      pytest.param(nyemission_registration_lines(2_500), id="nyemission registration"),
      pytest.param(fondemission_lines("2091", 25_000), id="fondemission"),
      pytest.param(minskning_lines(minskning_target_account("fri_fond"), 10_000), id="minskning to a free fund"),
      pytest.param(minskning_lines(minskning_target_account("aterbetalning"), 10_000), id="minskning repaid to holders"),
    ],
  )
  def test_balances_both_sides_above_zero_account_numbers_as_strings(self, lines: list[CapitalLine]) -> None:
    assert lines_balance(lines)
    for account, debit, credit in amounts(lines):
      assert isinstance(account, str) and len(account) == 4 and account.isdigit()
      assert debit == 0 or credit == 0

  def test_books_the_decision_d_source_k_2898_and_the_payout_d_2898_k_bank(self) -> None:
    assert amounts(dividend_decision_lines("2098", 500)) == [("2098", 500, 0), ("2898", 0, 500)]
    assert amounts(dividend_payout_lines("1940", 500)) == [("2898", 500, 0), ("1940", 0, 500)]

  def test_books_a_nyemission_on_2082_and_2097_and_moves_2082_to_2081_on_registration(self) -> None:
    assert amounts(nyemission_payment_lines("1930", 2_500, 97_500)) == [("1930", 100_000, 0), ("2082", 0, 2_500), ("2097", 0, 97_500)]
    assert amounts(nyemission_registration_lines(2_500)) == [("2082", 2_500, 0), ("2081", 0, 2_500)]

  def test_books_a_tillskott_to_2093_and_a_minskning_out_of_2081(self) -> None:
    assert amounts(contribution_lines("1930", 1, conditional=True)) == [("1930", 1, 0), ("2093", 0, 1)]
    assert amounts(minskning_lines("2091", 1)) == [("2081", 1, 0), ("2091", 0, 1)]
    assert minskning_target_account("forlusttackning") == "2091"
    assert minskning_target_account("aterbetalning") == "2890"

  def test_refuses_an_empty_posting_as_unbalanced(self) -> None:
    assert not lines_balance(dividend_decision_lines("2098", 0))
    # On the amounts the lines store, each line in whole öre.

    def line(account: str, debit: str, credit: str) -> CapitalLine:
      return {"account_number": account, "debit_amount": D(debit), "credit_amount": D(credit), "line_description": ""}

    assert not lines_balance([line("2098", "100.004", "0"), line("2097", "100.004", "0"), line("2898", "0", "200.01")])


class TestCheckPartyRef:
  @pytest.mark.parametrize("ref", [{"party_id": "p"}, {"name": "Anna Ek"}, {"name": "Bo Holding AB", "org_number": "556000-4615"}])
  def test_takes_a_party_or_a_name(self, ref: PartyRef) -> None:
    check_party_ref(ref, "aktieägaren")

  @pytest.mark.parametrize(
    ("ref", "code", "message"),
    [
      ({}, "BOLAGET_PARTY_INVALID", "Ange aktieägaren: en befintlig person eller ett namn."),
      ({"name": "  "}, "BOLAGET_PARTY_INVALID", "Ange aktieägaren: en befintlig person eller ett namn."),
      ({"name": "Bo AB", "org_number": "556000-4616"}, "BOLAGET_PARTY_INVALID", "Organisationsnumret för Bo AB är inte giltigt."),
      (
        {"name": "Anna", "org_number": "19811228-9874"},
        "BOLAGET_PERSONNUMMER_IN_APP_ONLY",
        "Ett personnummer registreras bara i Fortknox, under Aktiebok, aldrig i ett anrop.",
      ),
    ],
  )
  def test_refuses_no_name_a_false_org_number_and_a_personnummer(self, ref: PartyRef, code: str, message: str) -> None:
    with pytest.raises(PartyRefError) as raised:
      check_party_ref(ref, "aktieägaren")
    assert (raised.value.code, str(raised.value)) == (code, message)
