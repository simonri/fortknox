"""Port of the mapping half of src/extensions/general/stripe/__tests__/transaction-sync.test.ts, and of feed-import-source.test.ts."""

from decimal import Decimal
from typing import Any

from api.bookkeeping.feed_row_coverage import FEED_CONNECTOR_IMPORT_SOURCES
from api.expenses.receipt_hunt.agent_worklist import STRIPE_FEED_IMPORT_SOURCE
from api.stripe_payments.balance_rows import (
  STRIPE_IMPORT_SOURCE,
  is_ledger_currency,
  map_balance_transaction,
  stripe_external_id,
  stripe_fee_external_id,
  stripe_withheld_tax_external_id,
  withheld_tax_of,
)
from api.tests.webshops.stripe_feed import CREATED, amounts, charge, managed_sale, payout, refund, sec
from api.transactions.external_id import PROVIDER_BOOKING_ID_SOURCES

DAY_OF_CREATED = "2026-07-07"


def mapped(txn: Any, **options: bool) -> list[dict[str, Any]]:
  return [dict(row) for row in map_balance_transaction("acct_1", txn, **options)]


def sale_from(**source: Any) -> Any:
  return charge(source={"id": "ch_1", "object": "charge", **source})


class TestFrozenExternalIdFormats:
  """Stored keys in transactions.external_id. If one of these fails, you are about to orphan every previously imported Stripe row and
  re-import the whole feed: do not update the expectation without a coordinated backfill."""

  def test_main_row_id(self) -> None:
    assert stripe_external_id("acct_1", "txn_abc") == "stripe_acct_1_txn_abc"

  def test_fee_row_id(self) -> None:
    assert stripe_fee_external_id("acct_1", "txn_abc") == "stripe_acct_1_txn_abc_fee"

  def test_withheld_tax_row_id(self) -> None:
    assert stripe_withheld_tax_external_id("acct_1", "txn_abc") == "stripe_acct_1_txn_abc_withheld_tax"

  def test_the_booking_guard_trusts_the_feeds_ids_as_per_booking_references(self) -> None:
    # A different id between two Stripe rows proves two movements (crm#1271), only while the ids embed Stripe's own id.
    assert STRIPE_IMPORT_SOURCE in PROVIDER_BOOKING_ID_SOURCES


class TestImportSource:
  def test_the_core_list_of_feed_import_sources_names_stripes(self) -> None:
    assert STRIPE_IMPORT_SOURCE in FEED_CONNECTOR_IMPORT_SOURCES

  def test_the_receipt_hunt_worklist_reads_stripes_rows_by_the_feeds_own_import_source(self) -> None:
    assert STRIPE_FEED_IMPORT_SOURCE == STRIPE_IMPORT_SOURCE


class TestMapBalanceTransaction:
  def test_splits_a_charge_into_a_gross_row_and_a_negative_fee_row(self) -> None:
    shared = {"date": DAY_OF_CREATED, "currency": "SEK", "import_source": "stripe"}
    assert mapped(charge()) == [
      {
        **shared,
        "amount": Decimal(500),
        "external_id": "stripe_acct_1_txn_charge_1",
        "description": "Stripe-betalning Anna Andersson",
        "transaction_method": "card",
        "billing_country": None,
        "card_country": None,
      },
      {
        **shared,
        "amount": Decimal("-14.5"),
        "external_id": "stripe_acct_1_txn_charge_1_fee",
        "description": "Stripe-avgift (Stripe-betalning Anna Andersson)",
        "transaction_method": "fee",
      },
    ]

  def test_keeps_the_billing_country_and_the_card_country_apart_on_the_sale_row_only(self) -> None:
    [sale, fee] = mapped(
      sale_from(billing_details={"name": "Anna", "address": {"country": "se"}}, payment_method_details={"type": "card", "card": {"country": "US"}})
    )
    assert (sale["billing_country"], sale["card_country"]) == ("SE", "US")
    # The fee is Stripe's own: no buyer. A payout has none either.
    assert not {"billing_country", "card_country"} & fee.keys()
    [row] = mapped(payout())
    assert (row["billing_country"], row["card_country"]) == (None, None)

  def test_leaves_a_country_empty_when_stripe_states_none_or_none_in_iso_form(self) -> None:
    sale = mapped(sale_from(billing_details={"address": {"country": None}}, payment_method_details={"card": {"country": "USA"}}))[0]
    assert (sale["billing_country"], sale["card_country"]) == (None, None)

  def test_uses_the_charge_description_when_billing_details_carry_no_name(self) -> None:
    assert mapped(sale_from(description="Order 1042", billing_details={"name": None}))[0]["description"] == "Stripe-betalning Order 1042"

  def test_maps_a_zero_fee_refund_to_a_single_negative_row(self) -> None:
    [row] = mapped(refund("txn_refund_1", CREATED))
    assert (row["amount"], row["description"]) == (-200, "Stripe-återbetalning")
    assert (row["external_id"], row["transaction_method"]) == ("stripe_acct_1_txn_refund_1", "card")

  def test_maps_the_payout_row_with_the_po_id_in_the_description(self) -> None:
    [row] = mapped(payout())
    assert (row["amount"], row["description"]) == (Decimal("-485.5"), "Stripe-utbetalning po_1")
    assert (row["external_id"], row["transaction_method"]) == ("stripe_acct_1_txn_payout_1", "transfer")

  def test_labels_dispute_adjustments_as_tvist_via_reporting_category(self) -> None:
    [row, fee] = mapped(charge(id="txn_adj_1", type="adjustment", amount=-50_000, fee=1_500, reporting_category="dispute", source=None))
    assert (row["description"], row["transaction_method"]) == ("Stripe-tvist", "adjustment")
    assert (fee["amount"], fee["external_id"], fee["transaction_method"]) == (-15, "stripe_acct_1_txn_adj_1_fee", "fee")

  def test_maps_the_tax_type_to_a_fee(self) -> None:
    [row] = mapped(charge(id="txn_tax_1", type="tax", amount=-1_374, fee=0, description="Automatic Taxes (2026-07-26)", source=None))
    assert (row["description"], row["transaction_method"]) == ("Stripe: Automatic Taxes (2026-07-26)", "fee")

  def test_dates_rows_on_the_swedish_day_not_the_utc_day(self) -> None:
    # 2026-10-17T23:00:55Z is 01:00 on 18 October in Stockholm.
    assert [r["date"] for r in mapped(charge(created=1_792_278_055))] == ["2026-10-18", "2026-10-18"]
    # Winter time: 2026-12-31T23:30Z is already 1 January in Stockholm.
    assert mapped(charge(created=sec("2026-12-31T23:30:00Z")))[0]["date"] == "2027-01-01"

  def test_dates_rows_on_created_not_available_on(self) -> None:
    assert {r["date"] for r in mapped(charge(available_on=CREATED + 7 * 86_400))} == {DAY_OF_CREATED}


def test_is_ledger_currency_accepts_sek_in_any_case_and_nothing_else() -> None:
  assert [is_ledger_currency(charge(currency=c)) for c in ("sek", "SEK", "usd", "chf")] == [True, True, False, False]


class TestManagedPaymentsRows:
  def test_puts_the_withheld_tax_on_a_row_of_its_own_and_still_sums_to_the_balance_movement(self) -> None:
    txn = managed_sale()
    rows = mapped(txn)
    assert amounts(rows) == [("txn_mp_1", 110), ("txn_mp_1_fee", Decimal("-7.7")), ("txn_mp_1_withheld_tax", -22)]
    assert [r["description"] for r in rows] == [
      "Stripe-betalning Lab AB",
      "Stripe-avgift (Stripe-betalning Lab AB)",
      "Moms som Stripe redovisar (Stripe-betalning Lab AB)",
    ]
    assert sum(r["amount"] for r in rows) * 100 == txn.amount - txn.fee

  def test_marks_every_row_only_when_the_sync_says_stripe_sold_it(self) -> None:
    assert not any("stripe_managed_payments" in r for r in mapped(managed_sale()))
    marked = mapped(managed_sale(), managed_payments=True)
    assert [r["stripe_managed_payments"] for r in marked] == [True, True, True]

  def test_leaves_out_the_fee_row_when_the_whole_fee_is_withheld_tax(self) -> None:
    rows = mapped(managed_sale(fee=2_200, fee_details=[{"amount": 2_200, "currency": "sek", "type": "withheld_tax"}]))
    assert [r["external_id"] for r in rows] == ["stripe_acct_1_txn_mp_1", "stripe_acct_1_txn_mp_1_withheld_tax"]

  def test_splits_out_only_withheld_tax_in_the_transactions_own_currency(self) -> None:
    assert withheld_tax_of(charge(fee_details=[{"amount": 1_450, "currency": "sek", "type": "stripe_fee"}])) == 0
    assert withheld_tax_of(charge(fee_details=[{"amount": 500, "currency": "eur", "type": "withheld_tax"}])) == 0
    assert [r["amount"] for r in mapped(charge())] == [500, Decimal("-14.5")]
