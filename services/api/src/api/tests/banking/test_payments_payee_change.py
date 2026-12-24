"""Port of src/lib/payments/__tests__/payee-change.test.ts (11 its): api.transactions.payments.payee_change."""

from typing import Any

from api.transactions.payments.payee_change import (
  card_columns_for_key,
  card_payee_keys,
  classify_payee_change,
  payee_alert_for,
  payee_hold_for,
  payee_key_giro,
  payee_key_label,
  stated_payee_key,
)

CARD_BG: dict[str, Any] = {
  "bankgiro": "5050-1055",
  "plusgiro": None,
  "clearing_number": None,
  "account_number": None,
  "bank_account": None,
  "iban": None,
}
IBAN = "SE4550000000058398257466"
OTHER_IBAN = "SE3550000000054910000003"


def kind(invoice: dict[str, Any], card: dict[str, Any], **options: Any) -> str:
  return classify_payee_change(invoice, card, **options)["kind"]


class TestKeys:
  def test_reads_the_stated_account_in_the_databases_order_normalised(self) -> None:
    assert stated_payee_key({"payee_bankgiro": "5050-1055", "payee_plusgiro": "12345-6"}) == "bankgiro:50501055"
    assert stated_payee_key({"payee_plusgiro": " 1234 56-6 "}) == "plusgiro:1234566"
    assert stated_payee_key({"payee_clearing": "8327-9", "payee_account": "123 456 789"}) == "bank_account:83279:123456789"
    assert stated_payee_key({"payee_clearing": "8327", "payee_account": None}) is None
    assert stated_payee_key({"payee_iban": "se45 5000 0000 0583 9825 7466"}) == f"iban:{IBAN}"
    assert stated_payee_key({}) is None

  def test_lists_every_account_on_the_card_in_payment_priority(self) -> None:
    card = {
      "bankgiro": "5050-1055",
      "plusgiro": "1234566",
      "clearing_number": "3300",
      "account_number": "7001011234",
      "bank_account": "8327-9 123456789",
      "iban": IBAN,
    }
    assert card_payee_keys(card) == [
      "bankgiro:50501055",
      "plusgiro:1234566",
      "bank_account:3300:7001011234",
      "bank_account:8327:9123456789",
      f"iban:{IBAN}",
    ]
    assert card_payee_keys({"bank_account": "83279123456789"}) == []
    assert card_payee_keys({}) == []


class TestClassifyPayeeChange:
  def test_is_same_when_the_invoice_states_nothing_or_an_account_the_card_holds(self) -> None:
    assert classify_payee_change({}, CARD_BG) == {"kind": "same", "stated_key": None, "card_key": "bankgiro:50501055"}
    assert kind({"payee_bankgiro": "50501055"}, CARD_BG) == "same"
    # The card has both; the invoice prints only the plusgiro.
    assert kind({"payee_plusgiro": "1234566"}, {**CARD_BG, "plusgiro": "123456-6"}) == "same"

  def test_is_changed_when_the_card_has_accounts_and_the_invoice_states_another_also_across_types(self) -> None:
    assert classify_payee_change({"payee_bankgiro": "9020-0001"}, CARD_BG) == {
      "kind": "changed",
      "stated_key": "bankgiro:90200001",
      "card_key": "bankgiro:50501055",
    }
    # The backfill would have made this bankgiro the card's payment account silently.
    assert kind({"payee_bankgiro": "9020-0001"}, {"plusgiro": "1234566"}) == "changed"
    # A different bankgiro alerts whatever IBAN the footer prints beside it.
    assert kind({"payee_bankgiro": "9020-0001", "payee_iban": IBAN}, CARD_BG) == "changed"

  def test_compares_an_iban_only_where_the_card_pays_no_domestic_account(self) -> None:
    """crm#1220: the account a payment would use decides."""
    # The card's bankgiro on the invoice, an IBAN from its footer beside it.
    assert classify_payee_change({"payee_bankgiro": "5050-1055", "payee_iban": IBAN}, CARD_BG) == {
      "kind": "same",
      "stated_key": "bankgiro:50501055",
      "card_key": "bankgiro:50501055",
    }
    # Only the IBAN was read: a payment still uses the card's bankgiro.
    assert classify_payee_change({"payee_iban": IBAN}, CARD_BG) == {"kind": "same", "stated_key": f"iban:{IBAN}", "card_key": "bankgiro:50501055"}
    assert kind({"payee_iban": OTHER_IBAN}, {**CARD_BG, "iban": IBAN}) == "same"
    assert kind({"payee_iban": IBAN}, {"clearing_number": "3300", "account_number": "7001011234"}) == "same"
    # A card that pays an IBAN only: the IBAN is the account, and another one alerts.
    assert classify_payee_change({"payee_iban": OTHER_IBAN}, {"iban": IBAN}) == {
      "kind": "changed",
      "stated_key": f"iban:{OTHER_IBAN}",
      "card_key": f"iban:{IBAN}",
    }
    assert kind({"payee_iban": IBAN}, {"iban": IBAN}) == "same"
    # A domestic account a card with only an IBAN lacks would become the one paid.
    assert kind({"payee_bankgiro": "5050-1055", "payee_iban": IBAN}, {"iban": IBAN}) == "changed"
    # An empty card: nothing to differ from, whatever is stated.
    assert kind({"payee_iban": IBAN}, {}) == "new_supplier_account"
    # first_payment asks about the account a payment uses, the card's.
    assert kind({"payee_iban": IBAN}, CARD_BG, paid_payee_keys=["bankgiro:50501055"]) == "same"
    assert kind({"payee_iban": IBAN}, CARD_BG, paid_payee_keys=[]) == "first_payment"

  def test_is_new_supplier_account_when_the_card_has_no_account_at_all(self) -> None:
    assert classify_payee_change({"payee_bankgiro": "9020-0001"}, {}) == {
      "kind": "new_supplier_account",
      "stated_key": "bankgiro:90200001",
      "card_key": None,
    }

  def test_is_first_payment_for_a_card_account_nobody_paid_only_when_the_caller_read_the_paid_accounts(self) -> None:
    invoice = {"payee_bankgiro": "5050-1055"}
    assert kind(invoice, CARD_BG, paid_payee_keys=[]) == "first_payment"
    assert kind(invoice, CARD_BG, paid_payee_keys=["bankgiro:50501055"]) == "same"
    assert kind(invoice, CARD_BG) == "same"


class TestAlertAndHold:
  def test_alerts_a_changed_account_always_a_new_one_only_for_a_supplier_paid_before(self) -> None:
    assert payee_alert_for("changed", False) == "changed"
    assert payee_alert_for("new_supplier_account", True) == "new_supplier_account"
    assert payee_alert_for("new_supplier_account", False) is None
    assert payee_alert_for("first_payment", True) is None
    assert payee_alert_for("same", True) is None

  def test_holds_until_confirmed_and_a_rejection_holds_for_good(self) -> None:
    assert payee_hold_for("changed", None) == "payee_unconfirmed"
    assert payee_hold_for("new_supplier_account", None) == "payee_unconfirmed"
    assert payee_hold_for("changed", "rejected") == "payee_rejected"
    assert payee_hold_for("changed", "confirmed") is None
    assert payee_hold_for(None, "rejected") is None


class TestLabelsAndCardColumns:
  def test_labels_a_key_as_people_read_it_and_finds_the_giro_for_a_lookup(self) -> None:
    assert payee_key_label("bankgiro:50501055") == "BG 5050-1055"
    assert payee_key_label("plusgiro:1234566") == "PG 123456-6"
    assert payee_key_label("bank_account:8327:123456789") == "8327 123456789"
    assert payee_key_label(f"iban:{IBAN}") == "IBAN SE45 5000 0000 0583 9825 7466"
    assert payee_key_giro("bankgiro:50501055") == {"giro": "50501055", "type": "bankgiro"}
    assert payee_key_giro("bank_account:8327:123456789") is None

  def test_writes_the_account_so_a_payment_reads_it_first_keeping_lower_accounts(self) -> None:
    assert card_columns_for_key("bankgiro:90200001") == {"bankgiro": "9020-0001"}
    assert card_columns_for_key("plusgiro:1234566") == {"bankgiro": None, "plusgiro": "123456-6"}
    assert card_columns_for_key("bank_account:8327:123456789") == {
      "bankgiro": None,
      "plusgiro": None,
      "clearing_number": "8327",
      "account_number": "123456789",
    }
    assert card_columns_for_key(f"iban:{IBAN}") == {"iban": IBAN}
    assert card_columns_for_key("nonsense") is None
    # What it writes resolves back to the same key on the card.
    for key in ("bankgiro:90200001", "plusgiro:1234566", "bank_account:8327:123456789"):
      assert card_payee_keys({**CARD_BG, "plusgiro": "1111111", **(card_columns_for_key(key) or {})})[0] == key
