"""Port of src/lib/expenses/__tests__/expense-claim-vat.test.ts (18 cases, one over seven merchant categories). The two VAT
number helpers are the vat module's: normalize_vat_number is faked with its TS body while it is a stub, and the address
rule answers None (no case but its own gives an address abroad)."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

import pytest
from api.expenses.expense_claim_vat import (
  EXPENSE_VAT_CASES,
  expense_claim_reverse_charge_lines,
  expense_vat_cases_for_receipt,
  reverse_charge_for_vat_case,
  vat_case_from_receipt,
)
from api.money import sum_ore, to_double
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.tenancy.owner_fakes import normalize_vat_number
from api.vat import service as vat


@pytest.fixture(autouse=True)
def _vat_number(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, vat, "normalize_vat_number", normalize_vat_number)


@pytest.fixture
def no_address(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_if_stubbed(monkeypatch, vat, "swedish_vat_number_abroad", lambda _identity: None)


def _answer(currency: str, vat_amount: float | None, seller_vat_number: str | None = None) -> str | None:
  return vat_case_from_receipt(currency=currency, vat_amount=vat_amount, seller_vat_number=seller_vat_number)


def _legs(lines: list[dict[str, Any]] | None) -> list[tuple[str, float, float]] | None:
  if lines is None:
    return None
  return [(line["account_number"], to_double(line["debit_amount"]), to_double(line["credit_amount"])) for line in lines]


def _row(treatment: str, rate: float | None) -> Mapping[str, Any]:
  return {"default_vat_treatment": treatment, "default_vat_rate": rate}


@pytest.mark.usefixtures("no_address")
class TestVatCaseFromReceipt:
  """crm#1028: never guess the moms."""

  def test_answers_only_from_vat_the_receipt_shows(self) -> None:
    assert _answer("SEK", 125) == "domestic"
    assert _answer("sek", 25, "SE556677889901") == "domestic"
    assert _answer("EUR", 20) == "abroad"
    assert _answer("EUR", 20, "DE123456789") == "abroad"
    assert _answer("USD", 4.5, "EU372000041") == "abroad"

  def test_leaves_the_answer_to_the_user_when_the_receipt_shows_no_vat_whatever_the_currency(self) -> None:
    # A foreign SaaS receipt without VAT, a taxi abroad and a Swedish receipt without moms look the same.
    assert _answer("USD", 0) is None
    assert _answer("EUR", 0, "IE6388047V") is None
    assert _answer("SEK", 0) is None

  def test_leaves_the_answer_to_the_user_when_the_vat_was_not_read(self) -> None:
    assert _answer("EUR", None) is None
    assert _answer("SEK", None) is None

  def test_does_not_call_sek_moms_swedish_when_the_seller_vat_number_is_from_another_country(self) -> None:
    assert _answer("SEK", 250, "IE6388047V") is None
    assert _answer("SEK", 250, "ie 638 8047 v") is None
    # A number without a country prefix says nothing about where the seller is.
    assert _answer("SEK", 250, "12-3456789") == "domestic"

  def test_does_not_call_vat_in_another_currency_foreign_when_the_vat_number_is_swedish(self) -> None:
    assert _answer("EUR", 25, "SE556677889901") is None
    assert _answer("usd", 25, "se 5566778899 01") is None
    assert _answer("EUR", 25, "12-3456789") == "abroad"


@pytest.mark.needs_stub("api.vat.service.swedish_vat_number_abroad")
def test_does_not_call_sek_moms_swedish_when_the_swedish_vat_number_sits_beside_an_address_abroad() -> None:
  """A business established abroad can hold a Swedish VAT number; whether it is established here for the sale decides whose
  VAT it is, and the receipt does not tell (ML 2023:200 16 kap. 4 §)."""
  abroad = vat_case_from_receipt(currency="SEK", vat_amount=30, seller_vat_number="SE502012345601", seller_address="1 Example Road\nSingapore 123456")
  assert abroad is None
  at_home = vat_case_from_receipt(currency="SEK", vat_amount=30, seller_vat_number="SE556677889901", seller_address="Storgatan 1, 111 22 Stockholm")
  assert at_home == "domestic"


def test_an_address_the_vat_module_places_abroad_is_asked(monkeypatch: pytest.MonkeyPatch) -> None:
  """Python-only, until the vat module lands: the address rule is asked with the receipt's identity and decides."""
  asked: list[Any] = []

  def abroad(identity: Any) -> str:
    asked.append(identity)
    return "SG"

  monkeypatch.setattr(vat, "swedish_vat_number_abroad", abroad)
  assert vat_case_from_receipt(currency="SEK", vat_amount=30, seller_vat_number="SE502012345601", seller_address="Singapore") is None
  assert asked == [{"vatNumber": "SE502012345601", "address": "Singapore"}]


class TestExpenseVatCasesForReceipt:
  """What the dialog offers (crm#1028 review)."""

  def test_offers_every_answer_the_gross_one_before_reverse_charge_when_the_category_says_nothing(self) -> None:
    assert expense_vat_cases_for_receipt(None) == ("domestic", "abroad", "reverse_charge_eu", "reverse_charge_non_eu")
    assert expense_vat_cases_for_receipt("other") == EXPENSE_VAT_CASES
    assert expense_vat_cases_for_receipt() == EXPENSE_VAT_CASES

  @pytest.mark.parametrize("merchant_category", ["restaurant", "cafe", "taxi", "parking", "fuel", "grocery", "hotel"])
  def test_offers_no_reverse_charge_for_a_receipt_taxed_where_it_is_bought(self, merchant_category: str) -> None:
    assert expense_vat_cases_for_receipt(merchant_category) == ("domestic", "abroad")

  def test_asks_for_a_foreign_taxi_receipt_without_vat_and_offers_the_gross_answer_instead_of_reverse_charge(self) -> None:
    assert _answer("USD", 0) is None
    offered = expense_vat_cases_for_receipt("taxi")
    assert "abroad" in offered
    assert [reverse_charge_for_vat_case(case) for case in offered] == [None, None]


def test_reverse_charge_for_vat_case_maps_the_two_reverse_charge_answers_to_their_kind_and_nothing_else() -> None:
  assert [(case, reverse_charge_for_vat_case(case)) for case in EXPENSE_VAT_CASES] == [
    ("domestic", None),
    ("abroad", None),
    ("reverse_charge_eu", "eu_services"),
    ("reverse_charge_non_eu", "non_eu_services"),
  ]


class TestExpenseClaimReverseChargeLines:
  def test_books_the_fiktiv_moms_and_the_ruta_21_basis_pair_on_an_ordinary_cost_account(self) -> None:
    assert _legs(expense_claim_reverse_charge_lines(1000, "eu_services", "6540", None)) == [
      ("2645", 250, 0),
      ("2614", 0, 250),
      ("4535", 1000, 0),
      ("4598", 0, 1000),
    ]

  def test_puts_a_seller_outside_the_eu_in_ruta_22(self) -> None:
    assert _legs(expense_claim_reverse_charge_lines(Decimal("262.5"), "non_eu_services", "5420", None)) == [
      ("2645", 65.63, 0),
      ("2614", 0, 65.63),
      ("4531", 262.5, 0),
      ("4598", 0, 262.5),
    ]

  def test_adds_no_basis_pair_on_an_account_that_reports_the_ruta_itself_and_takes_its_rate(self) -> None:
    # 4531 is ruta 22 at 25 %; 4532 is ruta 22 at 12 %, so its fiktiv moms is 12 % on 2624.
    assert _legs(expense_claim_reverse_charge_lines(1000, "non_eu_services", "4531", None)) == [("2645", 250, 0), ("2614", 0, 250)]
    assert _legs(expense_claim_reverse_charge_lines(1000, "non_eu_services", "4532", None)) == [("2645", 120, 0), ("2624", 0, 120)]

  def test_reads_the_chart_row_as_the_declaration_does(self) -> None:
    """A reverse-charge momskod makes the account report its own ruta."""
    configured = _row("reverse_charge_eu_services", None)
    assert _legs(expense_claim_reverse_charge_lines(1000, "eu_services", "6541", configured)) == [("2645", 250, 0), ("2614", 0, 250)]
    lines = expense_claim_reverse_charge_lines(1000, "eu_services", "6540", _row("standard_25", 0.25))
    assert lines is not None and len(lines) == 4

  def test_still_books_the_complete_set_on_a_cost_account_outside_class_4_to_6(self) -> None:
    """A course on 7610."""
    complete = [("2645", 100, 0), ("2614", 0, 100), ("4535", 400, 0), ("4598", 0, 400)]
    assert _legs(expense_claim_reverse_charge_lines(400, "eu_services", "7610", None)) == complete
    # A momskod on a class 7 account puts nothing in a ruta, so the pair still books the base.
    assert _legs(expense_claim_reverse_charge_lines(400, "eu_services", "7610", _row("reverse_charge_eu_services", 0.25))) == complete

  def test_refuses_an_account_that_reports_its_own_ruta_for_another_purchase_than_the_answer(self) -> None:
    # 4531 is ruta 22 and 4535 ruta 21: the answer cannot move the base.
    assert expense_claim_reverse_charge_lines(1000, "eu_services", "4531", None) is None
    assert expense_claim_reverse_charge_lines(1000, "non_eu_services", "4535", None) is None
    assert expense_claim_reverse_charge_lines(1000, "eu_services", "4515", None) is None
    assert expense_claim_reverse_charge_lines(1000, "eu_services", "4425", _row("reverse_charge_domestic", 0.25)) is None
    assert expense_claim_reverse_charge_lines(1000, "eu_services", "6541", _row("reverse_charge_non_eu_services", 0.25)) is None

  def test_refuses_a_purchase_account_that_declares_another_box_itself_instead_of_declaring_the_base_twice(self) -> None:
    # A reverse-charge momskod without a Swedish rate still reports ruta 21 by its treatment.
    rateless = _row("reverse_charge_eu_services", 0)
    assert expense_claim_reverse_charge_lines(1000, "non_eu_services", "6541", rateless) is None
    assert expense_claim_reverse_charge_lines(1000, "eu_services", "6541", rateless) is None
    # The import basis (ruta 50) and trepartshandel (ruta 37), by number or by momskod.
    assert expense_claim_reverse_charge_lines(1000, "non_eu_services", "4545", None) is None
    assert expense_claim_reverse_charge_lines(1000, "eu_services", "4512", None) is None
    assert expense_claim_reverse_charge_lines(1000, "non_eu_services", "6550", _row("import_goods", 0.25)) is None
    assert expense_claim_reverse_charge_lines(1000, "eu_services", "6550", _row("triangulation_eu_goods", 0)) is None
    # The basis offset is no cost account.
    assert expense_claim_reverse_charge_lines(1000, "eu_services", "4598", None) is None

  def test_nets_to_zero_the_lines_never_change_what_the_claim_owes(self) -> None:
    lines = expense_claim_reverse_charge_lines(Decimal("1234.56"), "eu_services", "6540", None) or []
    assert len(lines) == 4
    assert sum_ore([line["debit_amount"] for line in lines]) == sum_ore([line["credit_amount"] for line in lines])
