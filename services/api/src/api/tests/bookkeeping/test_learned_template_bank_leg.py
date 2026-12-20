"""Port of src/lib/bookkeeping/__tests__/learned-template-bank-leg.test.ts (new at f55bc8614, bookkeeping.delta.12).

crm#1046: a learned counterparty template books its bank side on the transaction's own settlement ledger, not the
ledger it was learned on. A user with several currency accounts (1932 EUR, 1934 GBP, ...) learned a card-fee template
on the GBP account (debit 6570 / credit 1934). Replayed on the same fee from the EUR account it booked credit 1934, and
commit_journal_entry refused it (BANK_BOOKING_SETTLEMENT_CHANGED). These tests go through the real replay
(build_mapping_result_from_counterparty_template), the shared rewrite (apply_settlement_account) and the real line
assembly (build_transaction_entry_lines), and assert exactly what that guard checks.

Every case but three (bankSideOf and isCashLedger, live since bookkeeping.delta.16 ported bankSideOf early, and the two
settleBankLeg cases, live since bookkeeping.delta.19 ported it early) reads code
the pin moved: applySettlementAccount's transaction-amount argument and its bank-leg rewrite
(mapping-engine.ts, bookkeeping.delta.21, which also brings bank-leg.ts's settleBankLeg along, since mapping-engine.ts
imports it) and bindTemplateToSettlementAccount (counterparty-templates.ts, bookkeeping.delta.19).
So each is a strict xfail until the chunks it reads close.
"""

import importlib
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import pytest
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.counterparty_templates import CounterpartyTemplateMatch, build_mapping_result_from_counterparty_template
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.money import round_ore
from api.tests.fixtures.accounted_rows import make_categorization_template, make_transaction
from api.tests.port_manifest import pending_repin

D = Decimal
EUR_LEDGER = "1932"

MAPPING_ENGINE = "src/lib/bookkeeping/mapping-engine.ts"
COUNTERPARTY_TEMPLATES = "src/lib/bookkeeping/counterparty-templates.ts"


def behind(*keys: str) -> pytest.MarkDecorator:
  """behind_pin over several files: a strict xfail while any of the delta chunks holding them is open."""
  pending = pending_repin("files")
  open_keys = [k for k in keys if k in pending]
  return pytest.mark.xfail(condition=bool(open_keys), reason=f"behind the pin until {', '.join(keys)} close", strict=True)


ENGINE_HEAD = behind(MAPPING_ENGINE)
BIND_HEAD = behind(COUNTERPARTY_TEMPLATES)
BOTH_HEAD = behind(MAPPING_ENGINE, COUNTERPARTY_TEMPLATES)


def apply_settlement_account(result: Any, bank_account: str, transaction_amount: Any) -> Any:
  return importlib.import_module("api.bookkeeping.mapping_engine").apply_settlement_account(result, bank_account, transaction_amount)


def settle_bank_leg(pair: Any, side: str, settlement: str) -> Any:
  return importlib.import_module("api.bookkeeping.bank_leg").settle_bank_leg(pair, side, settlement)


def bank_side_of(amount: Any) -> Any:
  return importlib.import_module("api.bookkeeping.bank_leg").bank_side_of(amount)


def is_cash_ledger(account: Any) -> bool:
  return importlib.import_module("api.bookkeeping.bank_leg").is_cash_ledger(account)


def bind_template_to_settlement_account(template: Any, amount: Any, settlement: str) -> Any:
  return importlib.import_module("api.bookkeeping.counterparty_templates").bind_template_to_settlement_account(template, amount, settlement)


def match(template: dict[str, Any]) -> CounterpartyTemplateMatch:
  return CounterpartyTemplateMatch(template=template, match_method="exact_normalized", confidence=0.9)


def eur_tx(amount: str, amount_sek: str) -> dict[str, Any]:
  """EUR transaction already converted to SEK, as a synced Wise row is."""
  return make_transaction(
    amount=D(amount),
    currency="EUR",
    amount_sek=D(amount_sek),
    exchange_rate=(D(amount_sek) / D(amount)).quantize(D("0.0001"), rounding=ROUND_HALF_UP),
    description="Card fee",
    merchant_name="Wise",
  )


def book(template: dict[str, Any], tx: dict[str, Any], settlement: str) -> tuple[Any, list[dict[str, Any]]]:
  """Replay a learned template on a transaction and assemble the verifikat lines."""
  mapping = apply_settlement_account(
    build_mapping_result_from_counterparty_template(match(template), tx, "enskild_firma", True),
    settlement,
    tx["amount"],
  )
  return mapping, build_transaction_entry_lines(tx, mapping)


def sum_debit(lines: list[dict[str, Any]]) -> Decimal:
  return round_ore(sum((D(str(line["debit_amount"])) for line in lines), D(0)))


def sum_credit(lines: list[dict[str, Any]]) -> Decimal:
  return round_ore(sum((D(str(line["credit_amount"])) for line in lines), D(0)))


def fee_learned_on_gbp() -> dict[str, Any]:
  return make_categorization_template(
    counterparty_name="wise card fee",
    debit_account="6570",
    credit_account="1934",
    vat_treatment=None,
    vat_account=None,
    category="expense_bank_fees",
  )


@ENGINE_HEAD
class TestLearnedTemplateReplayedOnAnotherCashAccount:
  """learned template replayed on another of the company's cash accounts (crm#1046)"""

  def test_outflow_the_fee_learned_on_1934_credits_the_eur_ledger_1932_not_1934(self) -> None:
    tx = eur_tx("-0.5", "-5.48")
    mapping, lines = book(fee_learned_on_gbp(), tx, EUR_LEDGER)

    assert mapping["debit_account"] == "6570"
    assert mapping["credit_account"] == EUR_LEDGER
    # What commit_journal_entry checks: a credit on the settlement ledger.
    assert any(line["account_number"] == EUR_LEDGER and line["credit_amount"] > 0 for line in lines)
    assert not any(line["account_number"] == "1934" for line in lines)
    assert sum_debit(lines) == sum_credit(lines)
    assert sum_debit(lines) == D("5.48")

  def test_inflow_a_refunded_fee_the_mirrored_entry_debits_the_eur_ledger_1932(self) -> None:
    tx = eur_tx("0.5", "5.48")
    mapping, lines = book(fee_learned_on_gbp(), tx, EUR_LEDGER)

    assert mapping["direction_mismatch"] is True
    assert mapping["debit_account"] == EUR_LEDGER
    assert mapping["credit_account"] == "6570"
    assert any(line["account_number"] == EUR_LEDGER and line["debit_amount"] > 0 for line in lines)
    assert not any(line["account_number"] == "1934" for line in lines)
    assert sum_debit(lines) == sum_credit(lines)

  def test_a_multi_line_pattern_learned_on_1934_settles_on_1932_every_other_line_untouched(self) -> None:
    pattern = [
      {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25},
      {"account": "6570", "type": "business", "side": "debit", "ratio": 0.6},
      {"account": "6991", "type": "business", "side": "debit", "ratio": 0.4},
    ]
    template = make_categorization_template(debit_account="6570", credit_account="1934", line_pattern=pattern)
    tx = eur_tx("-100", "-1095.5")
    _, lines = book(template, tx, EUR_LEDGER)

    settlement = [line for line in lines if line["account_number"] == EUR_LEDGER]
    assert len(settlement) == 1
    assert settlement[0]["credit_amount"] == D("1095.5")
    assert not any(line["account_number"] == "1934" for line in lines)
    assert sorted(line["account_number"] for line in lines) == ["1932", "2641", "6570", "6991"]
    assert sum_debit(lines) == sum_credit(lines)

  def test_a_multi_line_pattern_refund_debits_1932_mirrored(self) -> None:
    pattern = [{"account": "6570", "type": "business", "side": "debit", "ratio": 1}]
    template = make_categorization_template(debit_account="6570", credit_account="1934", line_pattern=pattern, vat_treatment=None)
    tx = eur_tx("20", "219.1")
    _, lines = book(template, tx, EUR_LEDGER)

    settlement = next((line for line in lines if line["account_number"] == EUR_LEDGER), None)
    assert settlement is not None and settlement["debit_amount"] == D("219.1")
    assert not any(line["account_number"] == "1934" for line in lines)
    assert sum_debit(lines) == sum_credit(lines)

  def test_is_a_no_op_on_the_account_the_template_was_learned_on(self) -> None:
    tx = make_transaction(amount=D("-6.5"), currency="GBP", amount_sek=D("-85.3"), exchange_rate=D("13.1231"))
    mapping, _ = book(fee_learned_on_gbp(), tx, "1934")
    assert mapping["debit_account"] == "6570"
    assert mapping["credit_account"] == "1934"


def transfer() -> dict[str, Any]:
  """Learned on a 1932 outflow: money moved from the EUR account to the GBP one."""
  return make_categorization_template(
    counterparty_name="wise transfer",
    debit_account="1934",
    credit_account="1932",
    vat_treatment=None,
    vat_account=None,
    category=None,
  )


@ENGINE_HEAD
class TestOwnAccountTransfersKeepTheirCounterLeg:
  def test_replayed_on_the_account_it_was_learned_on_unchanged(self) -> None:
    tx = eur_tx("-200", "-2191")
    mapping, lines = book(transfer(), tx, "1932")
    assert mapping["debit_account"] == "1934"
    assert mapping["credit_account"] == "1932"
    assert sum_debit(lines) == sum_credit(lines)

  def test_replayed_on_a_third_account_the_bank_side_moves_the_counter_1934_stays(self) -> None:
    tx = make_transaction(amount=D(-2191), currency="SEK")
    mapping, _ = book(transfer(), tx, "1935")
    assert mapping["debit_account"] == "1934"
    assert mapping["credit_account"] == "1935"

  def test_replayed_from_its_other_end_books_1934_to_1932_never_1934_against_itself(self) -> None:
    tx = make_transaction(amount=D(-150), currency="GBP", amount_sek=D("-1968.5"), exchange_rate=D("13.1233"))
    mapping, _ = book(transfer(), tx, "1934")
    assert mapping["debit_account"] == "1932"
    assert mapping["credit_account"] == "1934"

  def test_the_incoming_leg_on_1934_is_already_its_bank_side_unchanged(self) -> None:
    tx = make_transaction(amount=D(150), currency="GBP", amount_sek=D("1968.5"), exchange_rate=D("13.1233"))
    mapping, _ = book(transfer(), tx, "1934")
    assert mapping["debit_account"] == "1934"
    assert mapping["credit_account"] == "1932"


class TestApplySettlementAccountTheSharedBankLegRewrite:
  @ENGINE_HEAD
  def test_still_moves_the_1930_placeholder_of_a_category_booking_onto_the_settlement_ledger(self) -> None:
    tx = make_transaction(amount=D(-29), currency="SEK")
    mapping = build_mapping_result_from_category("expense_bank_fees", tx, True, "enskild_firma")
    assert mapping["credit_account"] == "1930"
    assert apply_settlement_account(mapping, "1940", tx["amount"])["credit_account"] == "1940"

  @ENGINE_HEAD
  def test_never_rewrites_a_1930_counter_leg_a_transfer_to_the_main_account_stays_one(self) -> None:
    transfer_to_main = {
      **build_mapping_result_from_category("expense_bank_fees", make_transaction(amount=D(-500)), True, "enskild_firma"),
      "debit_account": "1930",
      "credit_account": "1932",
    }
    out = apply_settlement_account(transfer_to_main, "1932", D(-500))
    assert out["debit_account"] == "1930"
    assert out["credit_account"] == "1932"

  # settleBankLeg itself was ported early by bookkeeping.delta.19.
  def test_leaves_a_non_cash_money_leg_2440_alone(self) -> None:
    # That is a different booking, not a stale bank account.
    pair = {"debit_account": "6570", "credit_account": "2440"}
    assert settle_bank_leg(pair, "credit", "1932") == pair

  # settleBankLeg itself was ported early by bookkeeping.delta.19.
  def test_is_a_no_op_when_the_bank_leg_already_is_the_settlement_ledger(self) -> None:
    pair = {"debit_account": "6570", "credit_account": "1930"}
    assert settle_bank_leg(pair, "credit", "1930") is pair

  def test_reads_the_bank_side_off_the_sign_and_cash_ledgers_off_the_bas_19xx_class(self) -> None:
    assert bank_side_of(-1) == "credit"
    assert bank_side_of(1) == "debit"
    assert is_cash_ledger("1934") is True
    assert is_cash_ledger("2440") is False
    assert is_cash_ledger("19") is False
    assert is_cash_ledger(None) is False


class TestBindTemplateToSettlementAccount:
  """bindTemplateToSettlementAccount: the proposal shows what will be booked"""

  @BIND_HEAD
  def test_an_expense_template_learned_on_1934_is_offered_on_1932_for_an_outflow_and_its_refund_alike(self) -> None:
    t = fee_learned_on_gbp()
    for amount in (D("-0.5"), D("0.5")):
      bound = bind_template_to_settlement_account(t, amount, EUR_LEDGER)
      assert bound["debit_account"] == "6570"
      assert bound["credit_account"] == EUR_LEDGER

  @BIND_HEAD
  def test_an_income_template_keeps_its_revenue_leg_and_moves_its_debit_bank_leg(self) -> None:
    t = make_categorization_template(debit_account="1934", credit_account="3044")
    bound = bind_template_to_settlement_account(t, D(1000), EUR_LEDGER)
    assert bound["debit_account"] == EUR_LEDGER
    assert bound["credit_account"] == "3044"

  @BOTH_HEAD
  def test_a_transfer_template_keeps_its_counter_leg_and_the_bound_proposal_books_what_the_server_books(self) -> None:
    t = make_categorization_template(debit_account="1934", credit_account="1932", vat_treatment=None)
    tx = make_transaction(amount=D(-150), currency="SEK")
    bound = bind_template_to_settlement_account(t, tx["amount"], "1935")
    assert bound["debit_account"] == "1934"
    assert bound["credit_account"] == "1935"
    booked, _ = book(t, tx, "1935")
    assert [booked["debit_account"], booked["credit_account"]] == [bound["debit_account"], bound["credit_account"]]
