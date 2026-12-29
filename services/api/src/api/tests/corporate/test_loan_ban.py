"""Port of src/lib/bolaget/owner-tax/__tests__/loan-ban.test.ts (13): the låneförbud (ABL 21:1-3, 21:8, 21:10) per circle and exception.
Conservative: everything the check cannot clear is flagged with a warning, nothing is refused."""

from decimal import Decimal
from typing import Any

import pytest
from api.corporate.owner_tax.loan_ban import LoanBanAssessment, LoanBanInput, assess_loan_ban


def assess(**over: Any) -> LoanBanAssessment:
  input_: LoanBanInput = {
    "direction": "lends",
    "kind": "loan",
    "relation": "none",
    "exception": "none",
    "party_kind": "person",
    "holder_capital_pct": None,
    "is_board": False,
    "is_ceo": False,
  }
  return assess_loan_ban({**input_, **over})  # type: ignore[typeddict-item]


def codes(assessment: LoanBanAssessment) -> list[str]:
  return [w["code"] for w in assessment["warnings"]]


class TestAssessLoanBan:
  def test_a_loan_the_company_takes_from_an_owner_is_outside_the_forbud(self) -> None:
    outside = {"status": "not_applicable", "circle": [], "exception": None, "special_list": False, "warnings": []}
    assert assess(direction="borrows", holder_capital_pct=100) == outside

  def test_a_borrower_outside_the_circle_is_not_flagged(self) -> None:
    r = assess()
    assert (r["status"], r["circle"], r["warnings"]) == ("outside_circle", [], [])

  @pytest.mark.parametrize(
    ("over", "circle"),
    [
      pytest.param({"holder_capital_pct": 30}, "holder", id="a shareholder"),
      pytest.param({"is_board": True}, "board", id="a board member"),
      pytest.param({"is_ceo": True}, "ceo", id="the VD"),
      pytest.param({"relation": "group_insider"}, "group_insider", id="an insider of another group company"),
      pytest.param({"relation": "related_person"}, "related_person", id="a spouse, cohabitant or relative"),
      pytest.param({"relation": "controlled_entity", "party_kind": "company"}, "controlled_entity", id="a legal person an insider controls"),
    ],
  )
  def test_in_the_circle_without_an_exception_is_flagged(self, over: dict[str, Any], circle: str) -> None:
    r = assess(**over)
    assert (r["status"], r["circle"], codes(r)) == ("prohibited", [circle], ["LOAN_BAN_PROHIBITED"])
    assert "21 kap. 1 §" in r["warnings"][0]["message_sv"]

  def test_a_shareholder_below_1_percent_is_outside_the_forbud_when_that_is_the_only_link(self) -> None:
    r = assess(holder_capital_pct=Decimal("0.5"))
    assert (r["status"], r["exception"], r["special_list"], r["warnings"]) == ("exception", "small_holding", False, [])

  def test_the_1_percent_exception_does_not_cover_a_small_shareholder_who_also_sits_on_the_board(self) -> None:
    r = assess(holder_capital_pct=Decimal("0.5"), is_board=True)
    assert (r["status"], r["circle"]) == ("prohibited", ["holder", "board"])

  def test_a_business_loan_and_a_dispensation_clear_the_loan_and_put_it_on_the_21_10_special_list(self) -> None:
    for exception in ("business_loan", "dispensation"):
      r = assess(holder_capital_pct=60, exception=exception)
      assert (r["status"], r["exception"], r["special_list"], codes(r)) == ("exception", exception, True, ["LOAN_SPECIAL_LIST"])

  def test_the_group_company_exception_clears_a_loan_to_a_company_not_to_a_person(self) -> None:
    group = {"holder_capital_pct": 100, "exception": "group_company"}
    company = assess(party_kind="company", **group)
    assert (company["status"], company["exception"], company["special_list"], company["warnings"]) == ("exception", "group_company", False, [])
    person = assess(**group)
    assert (person["status"], codes(person)) == ("prohibited", ["LOAN_BAN_GROUP_EXCEPTION_PERSON"])

  def test_security_for_an_insiders_debt_is_covered_the_same_way_21_3(self) -> None:
    r = assess(kind="security", is_ceo=True)
    assert r["status"] == "prohibited"
    assert r["warnings"][0]["message_sv"].startswith("Säkerheten")
