"""Ports of three head tests of src/lib/bookkeeping/bank-leg.ts:

- src/lib/bookkeeping/__tests__/bank-leg-net.test.ts (9), crm#1136: which lines of a verifikat are the bank side of a
  batch of bank rows. bulk_book_transactions measures its bank net with this rule; bank_net_account_test is the same rule
  for whoever previews it.
- src/lib/bookkeeping/__tests__/mapping-rule-account.test.ts (3).
- src/lib/bookkeeping/__tests__/card-bank-leg.test.ts (18): company cards on the bank leg. settle_bank_leg and
  template_bank_leg move a card ledger on the bank side when the caller names the company's card ledgers; a card row's
  booking is learned with the 1930 placeholder, so it replays on a bank row as K 1930 and never as K 2890; the card's
  payment (D 2890 / K 1930) is a transfer and stays as booked. The two learning cases store real rows.
"""

from typing import Any

import pytest
from api.bookkeeping.bank_leg import bank_net_account_test, learnable_bank_pair, mapping_rule_account, settle_bank_leg, template_bank_leg
from api.bookkeeping.counterparty_templates import bind_template_to_settlement_account, same_pair_but_bank_ledger, upsert_counterparty_template
from api.tests.bookkeeping.counterparty_db import template_rows
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs
from api.tests.fixtures.accounted_rows import make_transaction
from api.tests.fixtures.pg import seed_company
from sqlalchemy.ext.asyncio import AsyncSession

type Line = tuple[str, int, int]


def pair(debit_account: str | None, credit_account: str | None) -> dict[str, Any]:
  return {"debit_account": debit_account, "credit_account": credit_account}


def bank_net(settlement_ledgers: list[str], lines: list[Line]) -> int:
  """The bank net the function compares with the rows' sum."""
  is_bank_line = bank_net_account_test(settlement_ledgers)
  return sum(debit - credit for account, debit, credit in lines if is_bank_line(account))


class TestBankNetAccountTest:
  def test_counts_the_whole_1900_1999_range_for_rows_on_a_19xx_ledger(self) -> None:
    is_bank_line = bank_net_account_test(["1930"])
    assert all(map(is_bank_line, ["1900", "1930", "1931", "1940", "1999"]))
    assert not any(map(is_bank_line, ["1686", "1510", "2440", "3001", "2000", "1899"]))

  def test_never_takes_a_malformed_account_for_a_bank_line(self) -> None:
    assert not any(map(bank_net_account_test(["1930"]), ["193", "19300", "19ab", ""]))

  def test_counts_a_ledger_outside_19xx_on_that_ledger_alone(self) -> None:
    is_bank_line = bank_net_account_test(["1686"])
    assert is_bank_line("1686") is True
    assert not any(map(is_bank_line, ["1930", "1940", "1680", "1687"]))

  def test_counts_both_for_a_batch_across_a_19xx_ledger_and_another(self) -> None:
    is_bank_line = bank_net_account_test(["1930", "1686"])
    assert all(map(is_bank_line, ["1686", "1930", "1940"]))
    assert is_bank_line("3001") is False

  def test_counts_nothing_without_rows(self) -> None:
    assert bank_net_account_test([])("1930") is False


class TestTheBankNetOfAVerifikat:
  def test_a_charge_on_the_stripe_balance_the_1686_debit_is_the_row(self) -> None:
    assert bank_net(["1686"], [("1686", 125, 0), ("3001", 0, 100), ("2611", 0, 25)]) == 125

  def test_a_payout_from_the_stripe_balance_the_1930_debit_is_the_other_end(self) -> None:
    payout: list[Line] = [("1930", 1000, 0), ("1686", 0, 1000)]
    # The row on 1686 left the balance, and the row on 1930 is the same money arriving at the bank.
    assert bank_net(["1686"], payout) == -1000
    assert bank_net(["1930"], payout) == 1000

  def test_a_1686_row_booked_on_1930_does_not_move_its_ledger_at_all(self) -> None:
    assert bank_net(["1686"], [("1930", 125, 0), ("3001", 0, 125)]) == 0

  def test_rows_on_19xx_ledgers_net_over_the_range(self) -> None:
    assert bank_net(["1930"], [("1940", 125, 0), ("3001", 0, 125)]) == 125
    assert bank_net(["1930"], [("1940", 100, 0), ("1930", 0, 100)]) == 0


class TestMappingRuleAccount:
  def test_reads_the_debit_of_a_rule_learned_on_money_out(self) -> None:
    assert mapping_rule_account(pair("6212", "1930")) == "6212"
    assert mapping_rule_account(pair("6212", "2890")) == "6212"

  def test_reads_the_credit_of_a_rule_learned_on_money_in_whose_debit_is_the_bank(self) -> None:
    assert mapping_rule_account(pair("1930", "3001")) == "3001"
    assert mapping_rule_account(pair("1930", "1686")) == "1686"

  def test_reads_a_rule_between_two_own_19xx_ledgers_or_with_one_leg_missing_as_its_debit(self) -> None:
    assert mapping_rule_account(pair("1940", "1930")) == "1940"
    assert mapping_rule_account(pair("1930", None)) == "1930"
    assert mapping_rule_account(pair(None, "3001")) is None


class TestSettleBankLegWithTheCompanyCardLedgers:
  def test_moves_a_card_learned_k_2890_to_the_bank_rows_own_ledger(self) -> None:
    assert settle_bank_leg(pair("6540", "2890"), "credit", "1930", ["2890"]) == pair("6540", "1930")
    assert settle_bank_leg(pair("6540", "2890"), "credit", "1940", ["2890"]) == pair("6540", "1940")

  def test_leaves_2890_alone_when_it_is_no_card_of_the_company(self) -> None:
    assert settle_bank_leg(pair("6540", "2890"), "credit", "1930") == pair("6540", "2890")

  def test_moves_the_1930_placeholder_onto_the_card_ledger_on_a_card_row(self) -> None:
    assert settle_bank_leg(pair("6540", "1930"), "credit", "2890", ["2890"]) == pair("6540", "2890")
    # A refund on the card: money in, debit side.
    assert settle_bank_leg(pair("1930", "6540"), "debit", "2899", ["2899"]) == pair("2899", "6540")

  def test_leaves_the_card_payment_as_is_on_the_card_inflow_and_on_the_bank_outflow(self) -> None:
    # Card inflow (on 2890): the bank side is the debit, already the card.
    assert settle_bank_leg(pair("2890", "1930"), "debit", "2890", ["2890"]) == pair("2890", "1930")
    # Bank outflow (on 1930): the bank side is the credit, already 1930.
    assert settle_bank_leg(pair("2890", "1930"), "credit", "1930", ["2890"]) == pair("2890", "1930")
    # The same payment from a bank on 1940: only the bank leg moves.
    assert settle_bank_leg(pair("2890", "1930"), "credit", "1940", ["2890"]) == pair("2890", "1940")


class TestTemplateBankLegWithTheCompanyCardLedgers:
  MALL = ({"account": "6540", "side": "debit"}, {"account": "2641", "side": "debit"}, {"account": "2890", "side": "credit"})

  def test_moves_a_malls_card_line_onto_the_bank_rows_ledger(self) -> None:
    assert template_bank_leg(self.MALL, "credit", "1930", ["2890"]) == {"index": 2, "moves": True}

  def test_books_the_mall_as_saved_on_the_card_row_itself(self) -> None:
    assert template_bank_leg(self.MALL, "credit", "2890", ["2890"]) == {"index": 2, "moves": False}

  def test_without_the_card_ledgers_a_2890_line_is_no_bank_line(self) -> None:
    assert template_bank_leg(self.MALL, "credit", "1930") is None


class TestLearnableBankPair:
  def test_learns_a_card_purchase_with_the_bank_placeholder(self) -> None:
    assert learnable_bank_pair(pair("6540", "2890"), -349) == pair("6540", "1930")
    assert learnable_bank_pair(pair("6570", "2899"), -95) == pair("6570", "1930")
    assert learnable_bank_pair(pair("8410", "2480"), -12) == pair("8410", "1930")

  def test_learns_a_card_refund_with_the_bank_placeholder_on_the_debit_side(self) -> None:
    assert learnable_bank_pair(pair("2890", "6540"), 349) == pair("1930", "6540")

  def test_learns_the_card_payment_a_transfer_as_booked(self) -> None:
    payment = pair("2890", "1930")
    assert learnable_bank_pair(payment, 12345) is payment
    assert learnable_bank_pair(payment, -12345) is payment

  def test_leaves_bank_bookings_and_other_liabilities_alone(self) -> None:
    # 2893 is never a card: a bank-side 2893 is not rewritten.
    for booked in (pair("6540", "1930"), pair("2440", "1930"), pair("6540", "2893")):
      assert learnable_bank_pair(booked, -349) is booked


class TestSamePairButBankLedgerWithACardLedger:
  def test_reads_a_stored_k_2890_and_the_learned_k_1930_as_one_habit_when_2890_is_the_card(self) -> None:
    assert same_pair_but_bank_ledger(pair("6540", "2890"), "6540", "1930", ["2890"]) is True
    assert same_pair_but_bank_ledger(pair("6540", "2899"), "6540", "1930", ["2899"]) is True

  def test_keeps_reading_another_cost_account_as_a_correction(self) -> None:
    assert same_pair_but_bank_ledger(pair("6540", "2890"), "6550", "1930", ["2890"]) is False

  def test_without_the_card_ledgers_a_2899_pair_is_a_correction(self) -> None:
    assert same_pair_but_bank_ledger(pair("6540", "2899"), "6540", "1930") is False


class TestBindTemplateToSettlementAccountWithACardLedger:
  @staticmethod
  def _bound(debit: str, credit: str, amount: int, settlement: str, cards: list[str]) -> list[str]:
    bound = bind_template_to_settlement_account({"id": "t-1", **pair(debit, credit), "line_pattern": None}, amount, settlement, cards)
    return [bound["debit_account"], bound["credit_account"]]

  def test_replays_a_card_learned_template_on_a_bank_row_as_k_1930(self) -> None:
    assert self._bound("6540", "2890", -349, "1930", ["2890"]) == ["6540", "1930"]

  def test_leaves_the_payment_template_on_a_2899_cards_inflow_as_booked(self) -> None:
    assert self._bound("2899", "1930", 12345, "2899", ["2899"]) == ["2899", "1930"]


@pytest.mark.asyncio
class TestUpsertCounterpartyTemplateOnACardRow:
  @pytest.fixture(autouse=True)
  def _owners(self, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_counterparty_owner_stubs(monkeypatch)

  @staticmethod
  def _booked(debit_account: str, credit_account: str) -> dict[str, Any]:
    return {
      "rule": None,
      "debit_account": debit_account,
      "credit_account": credit_account,
      "risk_level": "NONE",
      "confidence": 0.9,
      "requires_review": False,
      "default_private": False,
      "vat_lines": [],
      "description": "Kortköp",
    }

  @pytest.mark.parametrize(
    ("merchant", "amount", "booked", "stored"),
    [
      pytest.param("Molnkontoret AB", -349, ("6540", "2890"), ("6540", "1930"), id="stores_the_bank_placeholder_never_the_card_ledger"),
      pytest.param("Eurocard", 12345, ("2890", "1930"), ("2890", "1930"), id="stores_the_card_payment_as_booked"),
    ],
  )
  async def test_stores(self, session: AsyncSession, merchant: str, amount: int, booked: tuple[str, str], stored: tuple[str, str]) -> None:
    company = await seed_company(session)
    tx = make_transaction(merchant_name=merchant, amount=amount, cash_account_id="card-1")
    await upsert_counterparty_template(session, company.company_id, tx, self._booked(*booked), "user_approved")
    assert [(row["debit_account"], row["credit_account"]) for row in await template_rows(session, company.company_id)] == [stored]
