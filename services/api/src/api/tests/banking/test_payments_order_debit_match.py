"""Port of src/lib/payments/orders/__tests__/debit-match.test.ts (16), and the pure half of link-by-debit.test.ts
(findLinkableOrderForDebit, 8 of its 19): which bank payment order a debit is the debit of."""

from typing import Any

from api.tests.fixtures.payment_order_rows import ORDER, debit, order, salary_debit, salary_order, tax_debit, tax_order
from api.transactions.payments.order_debit_match import (
  debit_in_execution_window,
  debit_names_payee,
  debit_of_transaction,
  find_linkable_order_for_debit,
  find_order_for_debit,
  is_debit_linkable_order,
)

SWEDBANK = debit()
# The same debit as a bank that writes nothing a matcher can read would report it.
BARE = {**SWEDBANK, "description": "UTBETALNING", "reference": None}


def found(match: dict[str, Any] | None) -> tuple[Any, ...] | None:
  return (match["order"]["id"], match["confidence"], match["basis"]) if match else None


class TestFindOrderForDebit:
  def test_matches_the_production_swedbank_debit_to_its_executed_order(self) -> None:
    assert found(find_order_for_debit(SWEDBANK, [order()])) == (ORDER, 0.98, "payee")

  def test_matches_by_the_end_to_end_id_whatever_its_case_before_amount_or_date(self) -> None:
    other = order(
      "other",
      supplier_invoice_id="inv-other",
      amount=9.5,
      requested_execution_date="2026-01-01",
      cash_account_id="acct-x",
      end_to_end_id=f"ACC{'b' * 32}",
    )
    row = {**BARE, "amount": -9.5, "end_to_end_id": f"ACC{'B' * 32}"}
    assert found(find_order_for_debit(row, [order(), other])) == ("other", 0.99, "end_to_end_id")

  def test_settles_a_unique_amount_account_and_date_match_without_payee_evidence_at_095(self) -> None:
    assert found(find_order_for_debit(BARE, [order()])) == (ORDER, 0.95, "amount_account_date")

  def test_lets_a_debit_the_feed_could_not_bind_to_an_account_match(self) -> None:
    assert found(find_order_for_debit({**SWEDBANK, "cash_account_id": None}, [order()])) == (ORDER, 0.98, "payee")

  def test_never_matches_a_debit_from_another_account(self) -> None:
    assert find_order_for_debit({**SWEDBANK, "cash_account_id": "another-account"}, [order()]) is None

  def test_never_matches_another_amount_a_credit_or_another_currency(self) -> None:
    assert find_order_for_debit({**SWEDBANK, "amount": -10.01}, [order()]) is None
    assert find_order_for_debit({**SWEDBANK, "amount": 10}, [order()]) is None
    assert find_order_for_debit({**SWEDBANK, "currency": "EUR"}, [order()]) is None

  def test_keeps_to_the_execution_window_by_booking_date_or_value_date(self) -> None:
    def on(day: str, value_date: str | None = None) -> bool:
      return find_order_for_debit({**SWEDBANK, "date": day, "value_date": value_date}, [order()]) is not None

    assert on("2026-10-12")
    assert on("2026-10-16")
    assert not on("2026-10-11")
    assert not on("2026-10-17")
    # Booked after a weekend, value-dated on the execution day.
    assert on("2026-10-20", "2026-10-14")

  def test_refuses_two_orders_of_the_same_amount_on_the_same_day_without_payee_evidence_and_picks_the_one_the_text_names(self) -> None:
    derome = order("order-derome", supplier_invoice_id="inv-derome", end_to_end_id=f"ACC{'1' * 32}", payee_bankgiro="50501055", payee_name="Derome Bygg AB")
    both = [order(), derome]
    assert find_order_for_debit(BARE, both) is None
    assert found(find_order_for_debit(SWEDBANK, both)) == (ORDER, 0.98, "payee")
    assert found(find_order_for_debit({**BARE, "description": "DEROME BYGG BG 5050-1055"}, both)) == ("order-derome", 0.98, "payee")
    assert found(find_order_for_debit({**BARE, "counterparty_account": "5050-1055"}, both)) == ("order-derome", 0.98, "payee")

  def test_ignores_orders_no_debit_may_settle(self) -> None:
    closed: list[dict[str, Any]] = [
      {"status": "approved"},
      {"status": "submitted"},
      {"supplier_invoice_payment_id": "sip-earlier"},
      {"supplier_invoice_id": None},
      {"provider_payment_id": None},
    ]
    for overrides in closed:
      assert find_order_for_debit(SWEDBANK, [order(**overrides)]) is None, overrides
    for status in ("accepted", "awaiting_second_signer"):
      assert found(find_order_for_debit(SWEDBANK, [order(status=status)])) == (ORDER, 0.98, "payee")

  def test_never_settles_by_amount_a_debit_that_carries_another_of_our_end_to_end_ids(self) -> None:
    assert find_order_for_debit({**SWEDBANK, "end_to_end_id": f"ACC{'f' * 32}"}, [order()]) is None
    assert found(find_order_for_debit({**SWEDBANK, "end_to_end_id": "NOTPROVIDED"}, [order()])) == (ORDER, 0.98, "payee")

  def test_answers_none_for_no_candidates(self) -> None:
    assert find_order_for_debit(SWEDBANK, []) is None


def test_the_execution_window_is_inclusive_at_both_ends() -> None:
  window = {"requested_execution_date": "2026-10-13"}
  days = ("2026-10-12", "2026-10-16", "2026-10-17")
  assert [debit_in_execution_window({**BARE, "date": day, "value_date": None}, window) for day in days] == [True, True, False]


class TestDebitNamesPayee:
  def test_finds_the_bankgiro_zero_padded_hyphenated_or_as_the_counterparty_account_never_inside_a_longer_number(self) -> None:
    assert debit_names_payee({**BARE, "description": "EXEMPEL BG 0000055778815"}, order())
    assert debit_names_payee({**BARE, "description": "BG 5577-8815"}, order())
    assert debit_names_payee({**BARE, "reference": "55778815"}, order())
    assert debit_names_payee({**BARE, "counterparty_account": "5577-8815"}, order())
    assert not debit_names_payee({**BARE, "description": "REF 155778815"}, order())
    assert not debit_names_payee({**BARE, "description": "REF 557788151"}, order())

  def test_finds_the_plusgiro_the_same_way_and_never_a_run_of_four_digits_or_fewer(self) -> None:
    long, short = (order(payee_bankgiro=None, payee_plusgiro=pg, payee_name="Okänd") for pg in ("12345-6", "1234"))
    assert debit_names_payee({**BARE, "description": "PG 123456"}, long)
    assert not debit_names_payee({**BARE, "description": "PG 1234"}, short)

  def test_matches_the_payee_iban_against_the_counterparty_iban_spaces_and_case_aside(self) -> None:
    payee = order(payee_bankgiro=None, payee_iban="SE4550000000058398257466", payee_name="Okänd")
    assert debit_names_payee({**BARE, "counterparty_iban": "se45 5000 0000 0583 9825 7466"}, payee)
    assert not debit_names_payee({**BARE, "counterparty_iban": "SE4550000000058398257467"}, payee)

  def test_finds_the_payee_name_by_its_significant_words_half_of_them_enough(self) -> None:
    def named(description: str, payee_name: str = "Exempel Systems AB") -> bool:
      return debit_names_payee({**BARE, "description": description}, order(payee_bankgiro=None, payee_name=payee_name))

    assert named("EXEMPEL SYSTEMS")
    assert named("Exempel System AB")
    assert named("SYSTEMS AB")
    assert not named("AB")
    assert not named("VATTENFALL")
    assert not named("ICA", "ICA AB")
    assert named("AKERI SVENSSON", "Åkeri Svensson AB")


class TestFindLinkableOrderForDebit:
  SIGNED = tax_order(signed_at="2026-10-26T17:09:00Z")

  def signed(self, **overrides: Any) -> dict[str, Any]:
    return {**self.SIGNED, **overrides}

  def test_links_the_signed_skattekonto_order_to_its_booked_debit_by_skatteverkets_hyphenated_bankgiro(self) -> None:
    assert find_linkable_order_for_debit(tax_debit(), [self.SIGNED]) == {"order": self.SIGNED, "basis": "payee"}

  def test_never_links_an_order_whose_signing_did_not_finish(self) -> None:
    assert not is_debit_linkable_order(tax_order())
    assert find_linkable_order_for_debit(tax_debit(), [tax_order()]) is None
    assert find_linkable_order_for_debit(tax_debit(), [self.signed(status="submitted")]) is None

  def test_never_links_another_amount_another_account_a_day_outside_the_window_or_an_order_linked_already(self) -> None:
    for overrides in ({"amount": -12344}, {"cash_account_id": None}, {"date": "2026-10-31"}):
      assert find_linkable_order_for_debit(tax_debit(**overrides), [self.SIGNED]) is None, overrides
    assert find_linkable_order_for_debit(tax_debit(), [self.signed(status="executed", matched_transaction_id="tx-other")]) is None

  def test_wants_the_debit_to_name_the_order_besides_its_amount(self) -> None:
    def basis(**overrides: Any) -> str | None:
      link = find_linkable_order_for_debit(tax_debit(**overrides), [self.SIGNED])
      return link["basis"] if link else None

    assert basis(description="BETALNING") is None
    assert basis(description="BETALNING OCR 1655446688087") == "reference"
    assert basis(description="BETALNING", end_to_end_id=self.SIGNED["end_to_end_id"].upper()) == "end_to_end_id"

  def test_never_links_by_amount_a_debit_that_carries_another_of_our_end_to_end_ids(self) -> None:
    assert find_linkable_order_for_debit(tax_debit(end_to_end_id=f"ACC{'f' * 32}"), [self.SIGNED]) is None

  def test_links_a_salary_payment_by_the_runs_message_compared_folded(self) -> None:
    assert find_linkable_order_for_debit(salary_debit(), [salary_order("s1")]) == {"order": salary_order("s1"), "basis": "reference"}

  def test_does_not_guess_between_two_salary_payments_of_the_same_amount_and_lets_the_payee_account_decide(self) -> None:
    twins = [salary_order("s1"), salary_order("s2", payee_clearing="6000", payee_account="123456789")]
    assert find_linkable_order_for_debit(salary_debit(), twins) is None
    assert find_linkable_order_for_debit(salary_debit(counterparty_account="000608123456789"), twins) == {"order": twins[1], "basis": "payee"}

  def test_leaves_supplier_invoice_orders_to_find_order_for_debit(self) -> None:
    assert find_linkable_order_for_debit(SWEDBANK, [order()]) is None
    assert find_order_for_debit(tax_debit(), [self.SIGNED]) is None


def test_a_stored_row_is_read_by_its_original_description() -> None:
  row = {**SWEDBANK, "original_description": "EXEMPEL BG 5577-8815", "description": "Min titel"}
  assert debit_of_transaction(row)["description"] == "EXEMPEL BG 5577-8815"
  assert debit_of_transaction({**row, "original_description": None})["description"] == "Min titel"
