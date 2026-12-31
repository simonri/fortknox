"""Port of src/lib/webshop-orders/__tests__/oss-underlag.test.ts (36): the underlag from verifikat, orders and rates in memory."""

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.currency.ecb import EcbEuroRate, EcbRateLookup
from api.webshop_orders.oss_underlag import (
  OssAccountCountry,
  OssChartAccount,
  OssClassifyInput,
  OssQuarter,
  classify_oss_bookings,
  finalize_oss_underlag,
  oss_accounts_of,
  oss_deadline,
  oss_quarter_bounds,
  oss_quarter_of,
  oss_rate_needs,
  rule_vat_account_countries,
)

Q3 = OssQuarter(2026, 3)
CLOSED: dict[str, Any] = {"refund_vouchers": [], "unaccounted": [], "warnings": []}


def line(account: str, value: float) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": max(-value, 0), "credit_amount": max(value, 0)}


def voucher(id_: str, lines: Mapping[str, float], **overrides: Any) -> dict[str, Any]:
  """A posted verifikat in Q3 with the given credit (positive) or debit (negative) per account."""
  return {
    "id": id_,
    "voucher_series": "A",
    "voucher_number": int(re.sub(r"\D", "", id_) or 1),
    "entry_date": "2026-08-15",
    "description": f"Order {id_}",
    "status": "posted",
    "reverses_id": None,
    "correction_of_id": None,
    "lines": [line(account, value) for account, value in lines.items()],
    **overrides,
  }


def entry(id_: str, net: float = 1000, vat: float = 190, **overrides: Any) -> dict[str, Any]:
  return voucher(id_, {"3106": net, "2670": vat}, **overrides)


def order(id_: str, **overrides: Any) -> dict[str, Any]:
  return {
    "id": id_,
    "platform": "shopify",
    "row_type": "order",
    "parent_order_id": None,
    "order_number": f"#{id_}",
    "customer_country": "DE",
    "currency": "SEK",
    "exchange_rate": 1,
    "vat_breakdown": [{"rate": 19, "net": 1000, "tax": 190}],
    "journal_entry_id": None,
    "manually_booked_journal_entry_id": None,
    "manually_booked_at": None,
    "invoice_id": None,
    "legacy_transaction_id": None,
    "is_paid": True,
    "paid_date": "2026-08-15",
    "order_date": "2026-08-15",
    **overrides,
  }


def refund(id_: str, net: float = 500, tax: float = 95, **overrides: Any) -> dict[str, Any]:
  return order(id_, row_type="refund", vat_breakdown=[{"rate": 19, "net": net, "tax": tax}], **{"parent_order_id": "o1", **overrides})


def shared(**overrides: Any) -> OssClassifyInput:
  return OssClassifyInput(**{"quarter": Q3, "revenue_accounts": {"3106"}, "vat_accounts": {"2670"}, **overrides})


# A chart with one sales account per country and rate and one VAT account per country, the way OSS is booked without an order feed.
COUNTRIES = {
  "3149": OssAccountCountry("DE", 19),
  "3150": OssAccountCountry("FR", 20),
  "3151": OssAccountCountry("DE", 7),
  "2671": OssAccountCountry("DE", None),
  "2672": OssAccountCountry("FR", None),
}


def by_account(*entries: dict[str, Any], **overrides: Any) -> OssClassifyInput:
  accounts = {"revenue_accounts": {"3106", "3149", "3150", "3151"}, "vat_accounts": {"2670", "2671", "2672"}, "account_countries": COUNTRIES}
  return shared(**accounts, entries=entries, **overrides)


def published(currency: str, day: str, rate: str) -> tuple[tuple[str, str], EcbRateLookup]:
  return (currency, day), EcbRateLookup(ok=True, rate=EcbEuroRate(currency, Decimal(rate), day))


RATES = dict([published("SEK", "2026-09-30", "11.331"), published("SEK", "2026-06-30", "10.9"), published("EUR", "2026-09-30", "1")])
SEK_Q3 = {"currency": "SEK", "for_date": "2026-09-30", "rate": Decimal("11.331"), "rate_date": "2026-09-30", "unavailable": False}
NOTHING = dict.fromkeys(("net_eur", "vat_eur", "corrections_vat_eur", "net_sek", "vat_sek", "corrections_vat_sek"), 0)


def underlag(input_: OssClassifyInput, rates: Mapping[tuple[str, str], EcbRateLookup] = RATES) -> dict[str, Any]:
  return finalize_oss_underlag(input_.quarter, classify_oss_bookings(input_), rates)


def row(country: str, vat_rate: float, net_eur: str, vat_eur: str, net_sek: str, vat_sek: str, orders: int, vouchers: int = 0) -> dict[str, Any]:
  amounts = {"net_eur": net_eur, "vat_eur": vat_eur, "net_sek": net_sek, "vat_sek": vat_sek}
  counts = {"order_count": orders, "voucher_count": vouchers, "rate_mismatch": False}
  return {"country": country, "vat_rate": Decimal(str(vat_rate)), **{key: Decimal(value) for key, value in amounts.items()}, **counts}


def q2_correction(country: str, vat_eur: str, vat_sek: str, refunds: int, vouchers: int) -> dict[str, Any]:
  period = {"year": 2026, "quarter": 2, "label": "Q2 2026"}
  return {
    "country": country,
    "period": period,
    "vat_eur": Decimal(vat_eur),
    "vat_sek": Decimal(vat_sek),
    "refund_count": refunds,
    "voucher_count": vouchers,
  }


def listed(id_: str, description: str, net_sek: float, vat_sek: float, entry_date: str = "2026-08-15") -> dict[str, Any]:
  return {
    "journal_entry_id": id_,
    "voucher_series": "A",
    "voucher_number": int(id_[1:]),
    "entry_date": entry_date,
    "description": description,
    "net_sek": net_sek,
    "vat_sek": vat_sek,
  }


# 1000 / 11.331 = 88.2534..., 190 / 11.331 = 16.7681...: two decimals, never whole euro.
ONE_ORDER = row("DE", 19, "88.25", "16.77", "1000", "190", 1)


def codes(result: dict[str, Any]) -> list[tuple[str, list[str]]]:
  return [(w["code"], w["order_numbers"]) for w in result["warnings"]]


def picked(result: dict[str, Any], *keys: str) -> list[tuple[Any, ...]]:
  return [tuple(r[key] for key in keys) for r in result["rows"]]


def test_bounds_each_quarter_and_names_its_deadline() -> None:
  assert oss_quarter_bounds(2026, 1) == ("2026-01-01", "2026-03-31")
  assert oss_quarter_bounds(2026, 3) == ("2026-07-01", "2026-09-30")
  assert oss_quarter_bounds(2024, 4) == ("2024-10-01", "2024-12-31")
  assert [oss_deadline(2026, quarter) for quarter in (1, 3, 4)] == ["2026-04-30", "2026-10-31", "2027-01-31"]
  assert [oss_quarter_of(day) for day in ("2026-06-30", "2026-10-01")] == [(2026, 2), (2026, 4)]


class TestOrders:
  def test_declares_a_booked_order_per_country_and_rate_in_euro_and_in_kronor_as_booked(self) -> None:
    result = underlag(shared(entries=[entry("e1")], orders=[order("o1", journal_entry_id="e1")]))
    assert result["rows"] == [ONE_ORDER]
    assert result["totals"] == {
      "net_eur": Decimal("88.25"),
      "vat_eur": Decimal("16.77"),
      "corrections_vat_eur": 0,
      "net_sek": 1000,
      "vat_sek": 190,
      "corrections_vat_sek": 0,
    }
    assert result["rates"] == [SEK_Q3]
    assert (result["ledger_vat_sek"], result["unaccounted"], result["warnings"], result["nil_return"]) == (190, [], [], False)
    assert result["period"] == {"year": 2026, "quarter": 3, "start": "2026-07-01", "end": "2026-09-30", "label": "Q3 2026", "deadline": "2026-10-31"}

  def test_keeps_each_country_and_rate_on_its_own_row_and_converts_each_currency_at_its_own_rate(self) -> None:
    result = underlag(
      shared(
        entries=[entry("e1"), entry("e2"), entry("e3", 400, 28)],
        orders=[
          order("o1", journal_entry_id="e1"),
          # A EUR shop: the amounts are already euro; kronor from the order's Riksbank rate.
          order("o2", journal_entry_id="e2", currency="EUR", exchange_rate=11.25, vat_breakdown=[{"rate": 19, "net": 100, "tax": 19}]),
          order("o3", journal_entry_id="e3", vat_breakdown=[{"rate": 7, "net": 400, "tax": 28}]),
        ],
      )
    )
    # 88.2534... + 100 = 188.25; 16.7681... + 19 = 35.77
    assert result["rows"] == [row("DE", 7, "35.3", "2.47", "400", "28", 1), row("DE", 19, "188.25", "35.77", "2125", "403.75", 2)]

  def test_nets_a_refund_of_a_sale_in_the_same_quarter_into_its_row(self) -> None:
    # Shopify stores a refund's buckets positive; the row type takes them back.
    result = underlag(shared(entries=[entry("e1"), entry("e2", -500, -95)], orders=[order("o1", journal_entry_id="e1"), refund("r1", journal_entry_id="e2")]))
    assert (result["rows"], result["corrections"]) == ([row("DE", 19, "44.13", "8.38", "500", "95", 2)], [])

  def test_a_refund_of_an_earlier_quarters_sale_corrects_that_quarter_at_that_quarters_rate(self) -> None:
    # Zettle-style negative buckets read the same as Shopify's positive ones.
    result = underlag(
      shared(entries=[entry("e2", -500, -95)], orders=[refund("r1", -500, -95, journal_entry_id="e2")], parent_booking_dates={"o1": "2026-05-20"})
    )
    assert result["rows"] == []
    # -95 / 10.9 = -8.7155...: the Q2 rate, so a full refund takes back what Q2 declared.
    assert result["corrections"] == [q2_correction("DE", "-8.72", "-95", 1, 0)]
    assert (result["totals"]["corrections_vat_eur"], result["totals"]["corrections_vat_sek"]) == (Decimal("-8.72"), -95)
    assert [rate["for_date"] for rate in result["rates"]] == ["2026-06-30"]
    assert result["nil_return"] is False

  def test_leaves_out_a_refund_whose_order_was_not_booked_as_an_oss_sale_and_says_so(self) -> None:
    result = underlag(shared(entries=[entry("e2", -500, -95)], orders=[refund("r1", journal_entry_id="e2")], parent_booking_dates={"o1": None}))
    assert (result["rows"], result["corrections"], result["nil_return"]) == ([], [], False)
    assert codes(result) == [("refund_parent_not_oss", ["#r1"])]

  def test_drops_a_verifikat_and_its_storno_and_follows_the_rattelse_that_replaced_it(self) -> None:
    pair = [entry("e1", status="reversed"), entry("e2", -1000, -190, reverses_id="e1")]
    orders = [order("o1", journal_entry_id="e1")]
    cancelled = underlag(shared(entries=pair, orders=orders))
    assert (cancelled["rows"], cancelled["unaccounted"], cancelled["ledger_vat_sek"], cancelled["nil_return"]) == ([], [], 0, True)
    corrected = underlag(shared(entries=[*pair, entry("e3", correction_of_id="e1")], orders=orders))
    assert (corrected["rows"], corrected["unaccounted"]) == ([ONE_ORDER], [])

  def test_still_counts_a_verifikat_in_its_own_quarter_when_the_storno_came_later(self) -> None:
    assert underlag(shared(entries=[entry("e1", status="reversed")], orders=[order("o1", journal_entry_id="e1")]))["rows"] == [ONE_ORDER]

  def test_lists_every_oss_account_verifikat_that_books_no_order_and_reconciles_to_the_ledger(self) -> None:
    result = underlag(
      shared(
        entries=[
          entry("e1"),
          entry("e7", 0, 25, description="Manuell OSS-justering"),
          # A storno of an earlier quarter's order: not this quarter's to place.
          entry("e8", -1000, -190, reverses_id="e-q2", entry_date="2026-07-02"),
        ],
        orders=[order("o1", journal_entry_id="e1")],
      )
    )
    assert result["unaccounted"] == [listed("e8", "Order e8", -1000, -190, "2026-07-02"), listed("e7", "Manuell OSS-justering", 0, 25)]
    assert (result["ledger_vat_sek"], result["totals"]["vat_sek"]) == (25, 190)
    # One warning for the list, whatever its length: the vouchers are not in the amounts.
    assert codes(result) == [("vouchers_without_order", [])]

  def test_never_answers_a_nil_return_for_a_sale_booked_by_hand_and_invents_no_country_for_it(self) -> None:
    result = underlag(shared(entries=[entry("e7", 80, 16, description="Manuell OSS-försäljning")]))
    assert (result["rows"], result["corrections"], result["totals"], result["rates"], result["ledger_vat_sek"]) == ([], [], NOTHING, [], 16)
    assert result["unaccounted"] == [listed("e7", "Manuell OSS-försäljning", 80, 16)]
    assert codes(result) == [("vouchers_without_order", [])]
    assert "vilket land" in result["warnings"][0]["message_sv"]
    assert "which country" in result["warnings"][0]["message_en"]
    assert result["nil_return"] is False

  def test_no_nil_return_for_any_verifikat_left_outside_the_payment_of_last_quarters_vat_included(self) -> None:
    # Debit on the OSS VAT account alone: a payment, or a correction to declare. The ledger does not say which.
    result = underlag(shared(entries=[entry("e9", 0, -190, description="Betalning OSS")]))
    assert (result["rows"], result["nil_return"]) == ([], False)
    assert [(v["journal_entry_id"], v["net_sek"], v["vat_sek"]) for v in result["unaccounted"]] == [("e9", 0, -190)]

  def test_no_nil_return_when_the_ledger_holds_oss_vat_that_no_row_and_no_warning_explains(self) -> None:
    # Marked as booked on a verifikat with OSS VAT, but the order row itself carries no VAT to place.
    marked = order("o1", manually_booked_journal_entry_id="e5", manually_booked_at="2026-08-16T10:00:00Z", vat_breakdown=[])
    result = underlag(shared(entries=[entry("e5")], orders=[marked]))
    assert (result["rows"], result["unaccounted"], result["warnings"]) == ([], [], [])
    assert (result["ledger_vat_sek"], result["nil_return"]) == (190, False)

  def test_counts_an_order_marked_as_booked_on_a_verifikat_that_carries_oss_lines(self) -> None:
    marked = order("o1", manually_booked_journal_entry_id="e5", manually_booked_at="2026-08-16T10:00:00Z")
    result = underlag(shared(entries=[entry("e5")], orders=[marked]))
    assert (result["rows"], result["unaccounted"]) == ([ONE_ORDER], [])

  def test_never_declares_sweden_an_unknown_country_or_an_order_without_an_exchange_rate(self) -> None:
    result = underlag(
      shared(
        entries=[entry("e1"), entry("e2"), entry("e3")],
        orders=[
          order("o1", journal_entry_id="e1", customer_country="SE"),
          order("o2", journal_entry_id="e2", customer_country=None),
          order("o3", journal_entry_id="e3", currency="USD", exchange_rate=None),
        ],
      )
    )
    assert result["rows"] == []
    assert codes(result) == [("orders_not_placeable", ["#o1", "#o2", "#o3"])]
    # The OSS accounts hold their VAT: no rows is a gap here, not a quarter without sales.
    assert (result["ledger_vat_sek"], result["nil_return"]) == (570, False)

  def test_leaves_0_percent_buckets_out_of_the_declaration(self) -> None:
    buckets = [{"rate": 19, "net": 1000, "tax": 190}, {"rate": 0, "net": 50, "tax": 0}]
    result = underlag(shared(entries=[entry("e1")], orders=[order("o1", journal_entry_id="e1", vat_breakdown=buckets)]))
    assert picked(result, "vat_rate") == [(19,)]

  def test_warns_about_unbooked_eu_orders_and_about_foreign_vat_booked_without_oss_accounts(self) -> None:
    result = underlag(
      shared(
        quarter_orders=[
          order("u1"),
          order("u2", is_paid=False),
          order("u3", manually_booked_at="2026-08-20T08:00:00Z"),
          order("u4", vat_breakdown=[{"rate": 0, "net": 100, "tax": 0}]),
          order("b1", journal_entry_id="elsewhere"),
          order("b2", journal_entry_id="elsewhere", customer_country="DK", vat_breakdown=[{"rate": 25, "net": 100, "tax": 25}]),
        ]
      )
    )
    assert codes(result) == [("unbooked_orders", ["#u1"]), ("foreign_vat_not_oss", ["#b1"])]
    assert "inte bokförda" in result["warnings"][0]["message_sv"]
    assert "not booked" in result["warnings"][0]["message_en"]
    # Orders known to be missing: an empty underlag is not a nil return yet.
    assert (result["rows"], result["nil_return"]) == ([], False)

  def test_warns_about_an_order_a_storno_released_and_counts_one_reversed_only_later(self) -> None:
    # r1: e1 and its storno s1 cancel; the order waits to be booked again. r2: e2 is reversed after the quarter, which held it.
    orders = [order("r1", journal_entry_id="e1"), order("r2", journal_entry_id="e2")]
    result = underlag(
      shared(
        entries=[entry("e1", status="reversed"), entry("s1", -1000, -190, reverses_id="e1"), entry("e2", status="reversed")],
        orders=orders,
        quarter_orders=orders,
        released_entry_ids={"e1", "e2"},
      )
    )
    assert codes(result) == [("unbooked_orders", ["#r1"])]
    assert result["rows"] == [ONE_ORDER]

  def test_keeps_the_kronor_and_leaves_the_euro_empty_while_the_ecb_rate_is_missing(self) -> None:
    unpublished = {("SEK", "2026-09-30"): EcbRateLookup(ok=True)}
    result = underlag(shared(entries=[entry("e1")], orders=[order("o1", journal_entry_id="e1")]), unpublished)
    assert result["rows"] == [{**ONE_ORDER, "net_eur": None, "vat_eur": None}]
    assert (result["totals"]["net_eur"], result["totals"]["vat_eur"], result["totals"]["vat_sek"]) == (None, None, 190)
    assert result["rates"] == [{**SEK_Q3, "rate": None, "rate_date": None, "unavailable": True}]
    assert codes(result) == [("rate_unavailable", [])]

  def test_answers_a_nil_return_for_a_quarter_without_oss_sales_and_needs_no_rate(self) -> None:
    classification = classify_oss_bookings(shared())
    assert oss_rate_needs(classification, Q3) == []
    result = finalize_oss_underlag(Q3, classification, {})
    assert (result["nil_return"], result["ledger_vat_sek"], result["unaccounted"], result["warnings"]) == (True, 0, [], [])
    assert result["totals"] == NOTHING

  def test_needs_the_quarter_end_rate_per_currency_and_each_corrected_quarters(self) -> None:
    orders = [order("o1", journal_entry_id="e1", currency="EUR", exchange_rate=11.2), refund("r1", journal_entry_id="e2", parent_order_id="o0")]
    classification = classify_oss_bookings(shared(entries=[entry("e1"), entry("e2", -500, -95)], orders=orders, parent_booking_dates={"o0": "2026-02-10"}))
    assert oss_rate_needs(classification, Q3) == [("SEK", "2026-03-31"), ("EUR", "2026-09-30")]


SALE = {"3149": 1000, "2671": 190}
STORNO = {"3149": -1000, "2671": -190}


class TestPlacedByAccounts:
  def test_declares_a_verifikat_that_books_no_order_under_its_sales_accounts_country_and_rate(self) -> None:
    result = underlag(by_account(voucher("e1", SALE)))
    assert result["rows"] == [row("DE", 19, "88.25", "16.77", "1000", "190", 0, 1)]
    assert result["rates"] == [SEK_Q3]
    assert {key: result[key] for key in CLOSED} == CLOSED
    assert (result["ledger_vat_sek"], result["nil_return"]) == (190, False)

  def test_gives_the_vat_on_a_shared_account_to_the_one_sale_it_is_booked_with(self) -> None:
    result = underlag(by_account(voucher("e1", {"3150": 500, "2670": 100})))
    assert picked(result, "country", "vat_rate", "net_sek", "vat_sek") == [("FR", 20, 500, 100)]

  def test_gives_each_country_its_own_vat_account_in_a_verifikat_that_sells_to_several(self) -> None:
    result = underlag(by_account(voucher("e1", {"3149": 1000, "3150": 500, "2671": 190, "2672": 100})))
    assert picked(result, "country", "vat_rate", "net_sek", "vat_sek", "voucher_count", "rate_mismatch") == [
      ("DE", 19, 1000, 190, 1, False),
      ("FR", 20, 500, 100, 1, False),
    ]

  def test_shares_one_vat_line_between_several_sales_by_what_their_rates_make_of_them(self) -> None:
    # Two German rates on the German VAT account, and France with it on the shared one.
    two_rates = voucher("e1", {"3149": 1000, "3151": 400, "2671": 218.01})
    result = underlag(by_account(two_rates, voucher("e2", {"3149": 1000, "3150": 500, "2670": 290})))
    # e1: 218.01 x 190 / 218 = 190.0087 to 19 % (190.01), and 7 % takes what is left, 28.00.
    assert picked(result, "country", "vat_rate", "net_sek", "vat_sek") == [("DE", 7, 400, 28), ("DE", 19, 2000, Decimal("380.01")), ("FR", 20, 500, 100)]
    assert result["totals"]["vat_sek"] == result["ledger_vat_sek"] == Decimal("508.01")

  def test_shares_by_unrounded_proportions_so_sales_of_a_few_ore_still_carry_their_part(self) -> None:
    # 0.02 at 19 % against 0.01 at 20 %: 38 parts to 20, and each rounds to one öre.
    result = underlag(by_account(voucher("e1", {"3149": 0.02, "3150": 0.01, "2670": 0.02})))
    ore = Decimal("0.01")
    assert picked(result, "country", "net_sek", "vat_sek") == [("DE", 2 * ore, ore), ("FR", ore, ore)]

  def test_leaves_a_verifikat_out_whole_when_a_sales_account_names_no_country_and_names_the_account(self) -> None:
    classification = classify_oss_bookings(by_account(voucher("e1", {"3149": 1000, "3106": 200, "2670": 230})))
    assert classification.rows == {}
    assert classification.accounts_without_country == ["3106"]
    assert [(v["journal_entry_id"], v["net_sek"], v["vat_sek"]) for v in classification.unaccounted] == [("e1", 1200, 230)]
    assert [w["code"] for w in classification.warnings] == ["vouchers_without_order"]

  def test_does_not_read_a_vat_line_with_no_sale_to_go_to_as_a_sale(self) -> None:
    payment = voucher("e9", {"2671": -190, "2672": -100}, description="Betalning OSS")
    # German sale, French VAT account: no French sale in the verifikat to carry it.
    result = underlag(by_account(payment, voucher("e10", {"3149": 1000, "2672": 190})))
    assert (result["rows"], result["accounts"], result["nil_return"]) == ([], [], False)
    assert [v["journal_entry_id"] for v in result["unaccounted"]] == ["e9", "e10"]

  def test_makes_the_storno_of_an_earlier_quarters_verifikat_a_correction_of_that_quarter(self) -> None:
    result = underlag(by_account(voucher("e8", STORNO, reverses_id="e-q2"), linked_entry_dates={"e-q2": "2026-05-20"}))
    # -190 / 10.9 = -17.431...
    assert (result["rows"], result["corrections"]) == ([], [q2_correction("DE", "-17.43", "-190", 0, 1)])
    assert {key: result[key] for key in CLOSED} == CLOSED

  def test_makes_the_rattelse_that_replaces_it_a_correction_of_that_quarter_too(self) -> None:
    # Booked on Germany in Q2, taken back and booked on France in Q3: both belong to Q2.
    replacement = voucher("e9", {"3150": 1000, "2672": 200}, correction_of_id="e-q2")
    result = underlag(by_account(voucher("e8", STORNO, reverses_id="e-q2"), replacement, linked_entry_dates={"e-q2": "2026-05-20"}))
    assert result["rows"] == []
    assert [(c["country"], c["period"]["label"], c["vat_sek"], c["voucher_count"]) for c in result["corrections"]] == [
      ("DE", "Q2 2026", -190, 1),
      ("FR", "Q2 2026", 200, 1),
    ]

  def test_leaves_a_storno_outside_when_the_verifikat_it_takes_back_cannot_be_read(self) -> None:
    result = underlag(by_account(voucher("e8", STORNO, reverses_id="gone")))
    assert (result["rows"], result["corrections"]) == ([], [])
    assert [v["journal_entry_id"] for v in result["unaccounted"]] == ["e8"]

  def test_takes_a_refund_booked_as_a_verifikat_of_its_own_off_the_quarter_and_lists_it(self) -> None:
    result = underlag(by_account(voucher("e1", SALE), voucher("e2", {"3149": -400, "2671": -76}, description="Kreditfaktura")))
    assert picked(result, "country", "net_sek", "vat_sek", "voucher_count", "rate_mismatch") == [("DE", 600, 114, 2, False)]
    assert result["refund_vouchers"] == [listed("e2", "Kreditfaktura", -400, -76)]
    assert codes(result) == [("refund_vouchers_netted", [])]
    assert "rättelse" in result["warnings"][0]["message_sv"]
    assert "correction" in result["warnings"][0]["message_en"]

  def test_marks_a_row_whose_booked_vat_is_not_the_rate_of_its_sales_and_lets_rounding_pass(self) -> None:
    wrong_rate = underlag(by_account(voucher("e1", {"3149": 1000, "2671": 210})))
    assert picked(wrong_rate, "vat_sek", "rate_mismatch") == [(210, True)]
    assert codes(wrong_rate) == [("vat_rate_mismatch", [])]
    # VAT booked on an account that is not an OSS VAT account never reaches the row.
    assert picked(underlag(by_account(voucher("e1", {"3149": 1000}))), "vat_sek", "rate_mismatch") == [(0, True)]
    # 1234.50 at 19 % is 234.555; booked as whole kronor it is 0.445 off.
    rounded = underlag(by_account(voucher("e1", {"3149": 1234.5, "2671": 235})))
    assert (picked(rounded, "vat_sek", "rate_mismatch"), rounded["warnings"]) == ([(235, False)], [])

  def test_lets_the_order_decide_when_a_verifikat_books_one_whatever_its_accounts_name(self) -> None:
    french = order("o1", journal_entry_id="e1", customer_country="FR", vat_breakdown=[{"rate": 20, "net": 1000, "tax": 200}])
    result = underlag(by_account(voucher("e1", {"3149": 1000, "2671": 200}), orders=[french]))
    assert result["rows"] == [row("FR", 20, "88.25", "17.65", "1000", "200", 1)]


def test_a_vat_account_takes_the_country_the_rules_name_it_for_when_they_name_one_other_eu_country() -> None:
  # The EU catch-all, two countries and Sweden say no single country: the account is shared.
  rules = {"2671": {"DE"}, "2670": {"EU"}, "2680": {"DE", "FR"}, "2690": {"SE"}}
  assert rule_vat_account_countries(rules) == {"2671": "DE"}


SALES = [
  OssChartAccount("3106", "Försäljning varor till annat EU-land, momspliktig", None, None),
  OssChartAccount("3149", "Försäljning OSS Tyskland 19 %", "DE", Decimal(19)),
  OssChartAccount("3150", "Försäljning enl. OSS (Frankrike 20%)", None, None),
  OssChartAccount("3152", "Försäljning OSS Spanien 21%", None, None),
]
VAT = [
  OssChartAccount("2611", "Utgående moms på försäljning inom Sverige, 25 %", None, None),
  OssChartAccount("2670", "Utgående moms på försäljning inom EU, OSS", None, None),
  OssChartAccount("2671", "Utgående moms OSS Tyskland", "DE", None),
  OssChartAccount("2672", "Utgående moms OSS Frankrike", None, None),
  OssChartAccount("2690", "Avräkning OSS Frankrike", None, None),
]


def account(number: str, name: str, kind: str, **own: Any) -> dict[str, Any]:
  unset = {"country": None, "vat_rate": None, "suggested_country": None, "suggested_vat_rate": None, "blocks_vouchers": False}
  return {"account_number": number, "account_name": name, "kind": kind, **unset, **own}


class TestOssAccountsOf:
  def test_lists_the_accounts_that_name_a_country_wait_for_one_or_state_one(self) -> None:
    accounts = oss_accounts_of(sales_accounts=SALES, vat_accounts=VAT, oss_vat_accounts={"2670", "2671"}, accounts_without_country=["3150"])
    assert accounts == [
      account("2671", "Utgående moms OSS Tyskland", "vat", country="DE"),
      account("2672", "Utgående moms OSS Frankrike", "vat", suggested_country="FR"),
      account("3149", "Försäljning OSS Tyskland 19 %", "sales", country="DE", vat_rate=19),
      account("3150", "Försäljning enl. OSS (Frankrike 20%)", "sales", suggested_country="FR", suggested_vat_rate=20, blocks_vouchers=True),
    ]

  def test_lists_nothing_for_a_company_whose_accounts_name_no_country_and_wait_for_none(self) -> None:
    unnamed = {"sales_accounts": [a for a in SALES if a.country is None], "vat_accounts": [a for a in VAT if a.country is None]}
    assert oss_accounts_of(**unnamed, oss_vat_accounts={"2670"}, accounts_without_country=[]) == []
