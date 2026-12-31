"""Ports of src/lib/webshop-orders/__tests__/booking-lines.test.ts (53) and payment-methods-seen.test.ts (3), ported early
with their module by webshops.api.01.
Its fallbackVatBreakdown cases beyond these are test_order_booking_lib.py's and the parity suite's."""

from collections.abc import Iterable
from decimal import Decimal
from typing import Any

import pytest
from api.money import round_ore
from api.webshop_orders.booking_lines import (
  DEFAULT_PAYMENT_ACCOUNT,
  WEBSHOP_PREFILL_ACCOUNTS,
  OrderBookingGap,
  build_order_booking,
  build_order_booking_lines,
  fallback_vat_breakdown,
  order_booking_description,
  payment_methods_seen,
  resolve_booking_warnings,
  resolve_payment_account,
)

Line = tuple[str, float, float]
SETTINGS: dict[str, Any] = {
  "platform": "woocommerce",
  "store_scope": "butik.example.se",
  "payment_method_account_map": {
    "swish": {"mode": "book", "account": "1930"},
    "klarna_payments": {"mode": "book", "account": "1580"},
    "bacs": {"mode": "invoice"},
  },
  "country_account_rules": [],
}
EXPORT = {"country": "NON_EU", "vat_rate": 0, "mode": "accounts", "revenue_account": "3105", "vat_account": None}
SHOPIFY: dict[str, Any] = {
  "platform": "shopify",
  "store_scope": "minbutik.myshopify.com",
  "payment_method_account_map": {},
  "country_account_rules": [{"country": "EU", "vat_rate": None, "mode": "accounts", "revenue_account": "3106", "vat_account": "2670"}, EXPORT],
}


def buckets(*lines: tuple[float, float, float]) -> list[dict[str, float]]:
  return [{"rate": rate, "net": net, "tax": tax} for rate, net, tax in lines]


def make_order(**overrides: Any) -> dict[str, Any]:
  order = {
    "row_type": "order",
    "order_number": "1042",
    "payment_method": "swish",
    "payment_method_title": "Swish",
    "currency": "SEK",
    "total": 500,
    "total_tax": 100,
    "total_sek": 500,
    "exchange_rate": 1,
    "vat_breakdown": buckets((25, 400, 100)),
    **overrides,
  }
  numeric = ("total", "total_tax", "total_sek", "exchange_rate")
  return order | {column: Decimal(str(order[column])) for column in numeric if order[column] is not None}


def to_country(country: str | None, **overrides: Any) -> dict[str, Any]:
  return make_order(**{"payment_method": "shopify_payments", "platform": "shopify", "customer_country": country, **overrides})


def refund(**overrides: Any) -> dict[str, Any]:
  return make_order(**{"row_type": "refund", "total": -500, "total_tax": -100, "total_sek": -500, **overrides})


def shown(lines: Iterable[dict[str, Any]]) -> list[Line]:
  return [(line["account_number"], float(line["debit_amount"]), float(line["credit_amount"])) for line in lines]


def booked(order: dict[str, Any], settings: dict[str, Any] | None = SETTINGS, *, balanced: bool = True, **options: Any) -> list[Line]:
  lines = build_order_booking_lines(order=order, settings=settings, **options)
  if balanced:
    assert sum(line["debit_amount"] for line in lines) == sum(line["credit_amount"] for line in lines)
  assert all(isinstance(line[side], Decimal) for line in lines for side in ("debit_amount", "credit_amount"))
  return shown(lines)


class TestPaymentAccount:
  def test_a_mapped_method_an_invoice_method_and_the_fallback(self) -> None:
    assert resolve_payment_account(make_order(), SETTINGS) == {"account": "1930", "invoiceMode": False, "mapped": True}
    assert resolve_payment_account(make_order(payment_method="bacs"), SETTINGS)["invoiceMode"] is True
    assert resolve_payment_account(make_order(payment_method="stripe"), SETTINGS)["account"] == DEFAULT_PAYMENT_ACCOUNT
    assert resolve_payment_account(make_order(), None)["account"] == DEFAULT_PAYMENT_ACCOUNT
    assert resolve_payment_account(make_order(payment_method=None), SETTINGS)["mapped"] is False

  def test_the_default_is_the_card_receivable_not_its_parent(self) -> None:
    assert DEFAULT_PAYMENT_ACCOUNT == "1686"


def test_the_prefill_set_covers_every_account_the_builder_emits() -> None:
  for rate in (25, 12, 6, 0):
    tax = 0 if rate == 0 else 20
    order = make_order(total=100.01, total_sek=100.01, total_tax=tax, vat_breakdown=buckets((rate, 80, tax)))
    assert {line[0] for line in booked(order, None, balanced=False)} <= set(WEBSHOP_PREFILL_ACCOUNTS)
  assert {"3740", "3004"} <= set(WEBSHOP_PREFILL_ACCOUNTS)


@pytest.mark.parametrize(
  ("total", "tax", "expected"),
  [(500, 100, (25, 400, 100)), (112, 12, (12, 100, 12)), (106, 6, (6, 100, 6)), (300, 0, (0, 300, 0)), (500, 50, (25, 450, 50))],
)
def test_the_fallback_breakdown_infers_the_rate(total: int, tax: int, expected: tuple[int, int, int]) -> None:
  assert fallback_vat_breakdown(total, tax) == buckets(expected)


class TestLines:
  def test_books_a_25_percent_order(self) -> None:
    assert booked(make_order()) == [("1930", 500, 0), ("3001", 0, 400), ("2611", 0, 100)]

  def test_splits_mixed_rates(self) -> None:
    order = make_order(total=723, total_tax=99, total_sek=723, vat_breakdown=buckets((25, 300, 75), (12, 100, 12), (6, 200, 12), (0, 24, 0)))
    booked_credits = {"3001": 300, "2611": 75, "3002": 100, "2621": 12, "3003": 200, "2631": 12, "3004": 24}
    assert booked(order) == [("1930", 723, 0), *((account, 0, amount) for account, amount in booked_credits.items())]

  def test_sends_the_rounding_residual_to_3740(self) -> None:
    assert booked(make_order(total=500.05, total_sek=500.05))[-1] == ("3740", 0, 0.05)

  def test_mirrors_refund_rows(self) -> None:
    assert booked(refund()) == [("1930", 0, 500), ("3001", 400, 0), ("2611", 100, 0)]

  def test_books_foreign_orders_in_sek_with_currency_metadata_on_money_lines(self) -> None:
    order = make_order(currency="EUR", total=100, total_tax=20, total_sek=1153, exchange_rate=11.53, vat_breakdown=buckets((25, 80, 20)))
    lines = build_order_booking_lines(order=order, settings=SETTINGS)
    assert [(ln["debit_amount"] or ln["credit_amount"], ln["amount_in_currency"], ln["currency"], ln["exchange_rate"]) for ln in lines] == [
      (1153, 100, "EUR", Decimal("11.53")),
      (round_ore(80 * 11.53), 80, "EUR", Decimal("11.53")),
      (round_ore(20 * 11.53), 20, "EUR", Decimal("11.53")),
    ]
    drifted = build_order_booking_lines(order=order | {"total_sek": Decimal("1153.40")}, settings=SETTINGS)
    assert drifted[-1]["account_number"] == "3740"
    assert "currency" not in drifted[-1]

  def test_honors_a_payment_account_override(self) -> None:
    assert booked(make_order(), payment_account="1686")[0] == ("1686", 500, 0)

  def test_uses_the_fallback_breakdown(self) -> None:
    assert booked(make_order(vat_breakdown=[])) == [("1930", 500, 0), ("3001", 0, 400), ("2611", 0, 100)]

  def test_books_a_negative_discount_bucket_on_the_opposite_side(self) -> None:
    # The old abs() logic booked C 3004 100 + D 3740 200: balanced, wrong.
    order = make_order(total=525, total_tax=125, total_sek=525, vat_breakdown=buckets((25, 500, 125), (0, -100, 0)))
    assert booked(order) == [("1930", 525, 0), ("3001", 0, 500), ("2611", 0, 125), ("3004", 100, 0)]

  def test_routes_revenue_through_the_template_with_vat_untouched(self) -> None:
    order = make_order(total=612, total_tax=93, total_sek=612, vat_breakdown=buckets((25, 300, 75), (12, 100, 12), (6, 100, 6), (0, 19, 0)))
    booked_credits = [("3041", 300), ("2611", 75), ("3042", 100), ("2621", 12), ("3043", 100), ("2631", 6), ("3100", 19)]
    lines = booked(order, revenue_accounts={25: "3041", 12: "3042", 6: "3043", 0: "3100"})
    assert lines == [("1930", 612, 0), *((account, 0, amount) for account, amount in booked_credits)]

  def test_a_rate_outside_the_template_keeps_its_default(self) -> None:
    order = make_order(total=487, total_tax=87, total_sek=487, vat_breakdown=buckets((25, 300, 75), (12, 100, 12)))
    assert [line[0] for line in booked(order, revenue_accounts={25: "3041"})] == ["1930", "3041", "2611", "3002", "2621"]

  def test_mirrors_refunds_through_the_template(self) -> None:
    assert booked(refund(), revenue_accounts={25: "3041"}) == [("1930", 0, 500), ("3041", 400, 0), ("2611", 100, 0)]

  def test_raises_without_a_resolved_sek_amount(self) -> None:
    with pytest.raises(ValueError, match="exchange rate"):
      build_order_booking_lines(order=make_order(currency="EUR", total_sek=None, exchange_rate=None), settings=SETTINGS)


class TestGap:
  """A gap between the gross total and the VAT buckets (crm#1993)."""

  def test_within_the_limit_stays_on_3740(self) -> None:
    order = make_order(total=500.4, total_sek=500.4)
    assert build_order_booking(order=order, settings=SETTINGS).gap is None
    assert booked(order)[-1] == ("3740", 0, 0.4)

  def test_a_refunds_untaxed_shipping_part_books_at_the_orders_one_rate(self) -> None:
    order = refund(total=-768, total_tax=-146, total_sek=-768, vat_breakdown=buckets((25, 583, 146)))
    assert build_order_booking(order=order, settings=SETTINGS).gap == OrderBookingGap(Decimal(39), "shipping")
    assert booked(order) == [("1930", 0, 768), ("3001", 583, 0), ("2611", 146, 0), ("3001", 31.2, 0), ("2611", 7.8, 0)]

  def test_a_foreign_orders_gap_is_split_in_its_currency(self) -> None:
    order = make_order(currency="EUR", total=110, total_tax=20, total_sek=1100, exchange_rate=10, vat_breakdown=buckets((25, 80, 20)))
    booking = build_order_booking(order=order, settings=SETTINGS)
    assert booking.gap == OrderBookingGap(Decimal(100), "shipping")
    assert [(ln["account_number"], ln["credit_amount"], ln["amount_in_currency"], ln["currency"]) for ln in booking.lines[3:]] == [
      ("3001", 80, 8, "EUR"),
      ("2611", 20, 2, "EUR"),
    ]
    booked(order)

  def test_a_two_rate_orders_gap_is_left_out(self) -> None:
    order = make_order(total=700, total_tax=112, total_sek=700, vat_breakdown=buckets((25, 400, 100), (12, 100, 12)))
    assert build_order_booking(order=order, settings=SETTINGS).gap == OrderBookingGap(Decimal(88), None)
    assert booked(order, balanced=False) == [("1930", 700, 0), ("3001", 0, 400), ("2611", 0, 100), ("3002", 0, 100), ("2621", 0, 12)]

  def test_buckets_above_the_gross_are_left_out(self) -> None:
    order = make_order(total=400, total_sek=400)
    assert build_order_booking(order=order, settings=SETTINGS).gap == OrderBookingGap(Decimal(-100), None)
    assert booked(order, balanced=False) == [("1930", 400, 0), ("3001", 0, 400), ("2611", 0, 100)]


VAT_FREE: dict[str, Any] = {"total_tax": 0, "vat_breakdown": buckets((0, 500, 0))}


class TestCountryRules:
  """The store's country rules (crm#1032)."""

  def test_books_each_bucket_on_the_rules_accounts(self) -> None:
    order = to_country("DE", total=160, total_sek=160, total_tax=21, vat_breakdown=buckets((19, 100, 19), (7, 39, 2)))
    assert booked(order, SHOPIFY) == [("1686", 160, 0), ("3106", 0, 100), ("2670", 0, 19), ("3106", 0, 39), ("2670", 0, 2)]

  def test_the_template_never_applies_to_a_bucket_a_rule_books(self) -> None:
    assert booked(to_country("DK"), SHOPIFY, revenue_accounts={25: "3011"})[1] == ("3106", 0, 400)

  def test_a_bucket_no_rule_covers_keeps_the_swedish_prefill(self) -> None:
    # Norway at 25 %: only the 0 % export rule exists.
    assert booked(to_country("NO"), SHOPIFY)[1:] == [("3001", 0, 400), ("2611", 0, 100)]

  def test_a_vat_free_order_outside_the_eu_is_export(self) -> None:
    assert booked(to_country("US", **VAT_FREE), SHOPIFY) == [("1686", 500, 0), ("3105", 0, 500)]

  def test_nothing_to_ship_books_as_services_and_its_refund_reverses_it(self) -> None:
    assert booked(to_country("US", **VAT_FREE, ships_nothing=True), SHOPIFY) == [("1686", 500, 0), ("3305", 0, 500)]
    returned = to_country("US", **VAT_FREE, ships_nothing=True, row_type="refund", total=-500, total_sek=-500)
    assert booked(returned, SHOPIFY) == [("1686", 0, 500), ("3305", 500, 0)]

  def test_a_woocommerce_order_ignores_the_rules(self) -> None:
    order = make_order(platform="woocommerce", customer_country="DK")
    assert booked(order, {**SHOPIFY, "platform": "woocommerce"})[1] == ("3001", 0, 400)

  def test_a_rule_answers_the_advisories(self) -> None:
    us, dk = to_country("US", **VAT_FREE), to_country("DK", currency="EUR")
    assert resolve_booking_warnings(us) == ["country_not_routed", "zero_rate_foreign"]
    assert resolve_booking_warnings(dk) == ["country_not_routed", "foreign_vat"]
    assert resolve_booking_warnings(us, SHOPIFY) == resolve_booking_warnings(dk, SHOPIFY) == []

  def test_warns_when_a_bucket_shipped_abroad_has_no_rule(self) -> None:
    assert resolve_booking_warnings(to_country("NO"), SHOPIFY) == ["country_not_routed"]

  def test_an_order_without_a_breakdown_warns_as_the_prefill_books_it(self) -> None:
    norway, denmark = to_country("NO", vat_breakdown=[]), to_country("DK", vat_breakdown=[])
    assert booked(norway, SHOPIFY)[1:] == [("3001", 0, 400), ("2611", 0, 100)]
    assert resolve_booking_warnings(norway, SHOPIFY) == resolve_booking_warnings(norway) == ["country_not_routed"]
    assert booked(denmark, SHOPIFY)[1] == ("3106", 0, 400)
    assert resolve_booking_warnings(denmark, SHOPIFY) == []

  def test_flags_a_zero_rate_prefill_without_a_breakdown(self) -> None:
    order = to_country("US", total_tax=0, vat_breakdown=[])
    assert booked(order, None)[1] == ("3004", 0, 500)
    assert resolve_booking_warnings(order) == ["country_not_routed", "zero_rate_foreign"]
    assert resolve_booking_warnings(order, SHOPIFY) == []

  def test_foreign_vat_stays_on_an_inferred_rate_even_when_routed(self) -> None:
    assert resolve_booking_warnings(to_country("DK", currency="EUR", vat_breakdown=[]), SHOPIFY) == ["foreign_vat"]


def swedish_settings(*rules: tuple[str, float | None, str | None], export: bool = True) -> dict[str, Any]:
  own = [{"country": c, "vat_rate": r, "mode": "swedish", **({"revenue_account": a} if a else {})} for c, r, a in rules]
  return {**SHOPIFY, "country_account_rules": [*own, *([EXPORT] if export else [])]}


class TestSwedishVatOnEuSales:
  """The store's own revenue account for EU sales with Swedish VAT (crm#1449)."""

  own = swedish_settings(("EU", None, "3012"))
  default = swedish_settings(("EU", None, None))

  def test_books_the_net_on_the_rules_account(self) -> None:
    assert booked(to_country("DE"), self.own) == [("1686", 500, 0), ("3012", 0, 400), ("2611", 0, 100)]

  def test_the_rules_account_outranks_the_template(self) -> None:
    assert booked(to_country("DE"), self.own, revenue_accounts={25: "3011"})[1] == ("3012", 0, 400)
    assert booked(to_country("SE"), self.own, revenue_accounts={25: "3011"})[1] == ("3011", 0, 400)

  def test_a_rule_without_an_account_keeps_the_default_or_the_template(self) -> None:
    assert booked(to_country("DE"), self.default)[1] == ("3001", 0, 400)
    assert booked(to_country("DE"), self.default, revenue_accounts={25: "3011"})[1] == ("3011", 0, 400)

  def test_drops_the_oss_currency_hint(self) -> None:
    order = to_country("DE", currency="EUR", total_sek=5600, exchange_rate=11.2)
    assert resolve_booking_warnings(order, self.own) == resolve_booking_warnings(order, self.default) == []
    assert resolve_booking_warnings(order) == ["country_not_routed", "foreign_vat"]
    # A Swedish order in euro is not covered by any rule either.
    assert resolve_booking_warnings(to_country("SE", currency="EUR"), self.own) == ["foreign_vat"]


class TestSverigeRow:
  """The store's own sales account for Sweden (crm#1449)."""

  def test_books_sweden_on_the_rows_account(self) -> None:
    # The store's order of 94.50 kr incl. 25 %, which booked on 3001 by default.
    settings = swedish_settings(("EU", None, "3011"), ("SE", None, "3011"))
    order = to_country("SE", total=94.5, total_sek=94.5, total_tax=18.9, vat_breakdown=buckets((25, 75.6, 18.9)))
    assert booked(order, settings) == [("1686", 94.5, 0), ("3011", 0, 75.6), ("2611", 0, 18.9)]
    assert resolve_booking_warnings(order, settings) == []

  def test_outranks_the_template_which_keeps_an_uncovered_rate(self) -> None:
    order = to_country("SE", total=556, total_sek=556, total_tax=106, vat_breakdown=buckets((25, 400, 100), (12, 50, 6)))
    lines = booked(order, swedish_settings(("SE", 25, "3011"), export=False), revenue_accounts={25: "3010", 12: "3022"})
    assert lines == [("1686", 556, 0), ("3011", 0, 400), ("2611", 0, 100), ("3022", 0, 50), ("2621", 0, 6)]

  def test_a_store_without_the_row_keeps_the_default(self) -> None:
    assert booked(to_country("SE"), SHOPIFY)[1:] == [("3001", 0, 400), ("2611", 0, 100)]


class TestNoDestinationCountry:
  def test_warns_when_the_store_has_rules_and_prefills_swedish(self) -> None:
    assert resolve_booking_warnings(to_country(None), SHOPIFY) == ["country_unknown"]
    assert booked(to_country(None), SHOPIFY)[1:] == [("3001", 0, 400), ("2611", 0, 100)]

  def test_ranks_before_the_currency_hint(self) -> None:
    assert resolve_booking_warnings(to_country(None, currency="EUR"), SHOPIFY) == ["country_unknown", "foreign_vat"]

  def test_warns_without_a_breakdown(self) -> None:
    assert resolve_booking_warnings(to_country(None, vat_breakdown=[]), SHOPIFY) == ["country_unknown"]

  def test_quiet_without_rules_or_on_another_platform(self) -> None:
    assert resolve_booking_warnings(to_country(None)) == []
    assert resolve_booking_warnings(to_country(None), {"country_account_rules": []}) == []
    assert resolve_booking_warnings(to_country(None, platform="woocommerce"), SHOPIFY) == []


class TestWarnings:
  @pytest.mark.parametrize(("country", "expected"), [("NO", ["zero_rate_foreign"]), ("SE", []), (None, [])])
  def test_a_zero_rate_amount_abroad(self, country: str | None, expected: list[str]) -> None:
    assert resolve_booking_warnings(make_order(total=2000, total_tax=0, vat_breakdown=buckets((0, 2000, 0)), customer_country=country)) == expected

  def test_vat_on_a_foreign_currency_order(self) -> None:
    order = make_order(currency="EUR", total=100, total_tax=20, vat_breakdown=buckets((25, 80, 20)), customer_country="DK")
    assert resolve_booking_warnings(order) == ["foreign_vat"]


class TestDescription:
  @pytest.mark.parametrize(
    ("columns", "expected"),
    [
      ({}, "Order 1042 (Swish)"),
      ({"payment_method_title": None}, "Order 1042 (swish)"),
      ({"payment_method": None, "payment_method_title": None}, "Order 1042"),
      ({"row_type": "refund"}, "Återbetalning order 1042"),
    ],
  )
  def test_labels_the_booking(self, columns: dict[str, Any], expected: str) -> None:
    assert order_booking_description(make_order(**columns)) == expected


def methods_seen(*rows: tuple[str | None, str | None, str]) -> list[tuple[Any, Any]]:
  seen = payment_methods_seen({"payment_method": m, "payment_method_title": t, "status": s} for m, t, s in rows)
  return [(entry["method"], entry["title"]) for entry in seen]


class TestPaymentMethodsSeen:
  def test_lists_each_method_once_in_first_seen_order(self) -> None:
    rows = [("SWISH", "Swish", "paid"), ("IZETTLE_CARD", "Kort", "paid"), ("SWISH", "Swish", "refunded")]
    assert methods_seen(*rows) == [("SWISH", "Swish"), ("IZETTLE_CARD", "Kort")]

  def test_skips_rows_without_a_method(self) -> None:
    assert methods_seen((None, None, "paid"), ("", None, "paid")) == []

  def test_a_needs_review_title_never_names_the_method(self) -> None:
    # Zettle stores why a purchase is held in the title of a needs_review row; a later row names the method.
    held = [("IZETTLE_CARD", "Dricks ingår: bokför manuellt", "needs_review"), ("IZETTLE_CASH", "Delad betalning: bokför manuellt", "needs_review")]
    assert methods_seen(*held, ("IZETTLE_CARD", "Kort", "paid")) == [("IZETTLE_CARD", "Kort"), ("IZETTLE_CASH", None)]
