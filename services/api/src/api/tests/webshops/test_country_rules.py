"""Ports of src/lib/webshop-orders/__tests__/country-routing.test.ts (39) and country-rule-checks.test.ts (20), ported early
with their modules by webshops.api.01."""

from typing import Any

import pytest
from api.webshop_orders.country_routing import (
  NO_OSS_PRESET_RULES,
  OSS_PRESET_RULES,
  BucketRoute,
  OrderRouting,
  alternative_account_for,
  is_destination_unknown,
  is_eu_rule_country,
  is_oss_rule,
  preset_accounts_for,
  resolve_country_rule,
  route_order_buckets,
  routed_country_of,
  same_country_rules,
  services_revenue_account_of,
  uses_revenue_template,
  uses_swedish_accounts,
)
from api.webshop_orders.country_rule_checks import country_rule_problems, oss_revenue_accounts, vat_account_in_swedish_declaration

NO_ACCOUNT = object()


def accounts(country: str, vat_rate: float | None, revenue_account: str, vat_account: str | None) -> dict[str, Any]:
  return {"country": country, "vat_rate": vat_rate, "mode": "accounts", "revenue_account": revenue_account, "vat_account": vat_account}


def swedish(country: str, vat_rate: float | None = None, revenue_account: Any = NO_ACCOUNT) -> dict[str, Any]:
  own = {} if revenue_account is NO_ACCOUNT else {"revenue_account": revenue_account}
  return {"country": country, "vat_rate": vat_rate, "mode": "swedish", **own}


def shopify(customer_country: str | None, **extra: Any) -> dict[str, Any]:
  return {"platform": "shopify", "customer_country": customer_country, **extra}


def woo(customer_country: str | None) -> dict[str, Any]:
  return {"platform": "woocommerce", "customer_country": customer_country}


def bucket(rate: float, net: float, tax: float) -> dict[str, Any]:
  return {"rate": rate, "net": net, "tax": tax}


NO_VOEC = accounts("NO", 25, "3105", "2890")
DE_OWN = accounts("DE", None, "3013", "2674")
SE_OWN = swedish("SE", None, "3011")
OSS_EU, EXPORT = OSS_PRESET_RULES
B25 = [bucket(25, 100, 25)]
ZERO = [bucket(0, 100, 0)]


class TestRoutedCountry:
  def test_applies_to_a_shopify_order_shipped_outside_sweden(self) -> None:
    assert routed_country_of(shopify("dk")) == "DK"

  @pytest.mark.parametrize("order", [shopify("SE"), shopify(None), shopify("  "), woo("DK")])
  def test_not_to_sweden_a_missing_country_or_another_platform(self, order: dict[str, Any]) -> None:
    # WooCommerce stores the billing country, not where the goods went.
    assert routed_country_of(order) is None


class TestDestinationUnknown:
  def test_unknown_when_a_store_with_rules_sends_no_country(self) -> None:
    assert is_destination_unknown(shopify(None), OSS_PRESET_RULES)
    assert is_destination_unknown(shopify("  "), NO_OSS_PRESET_RULES)

  def test_a_store_without_rules_keeps_the_swedish_booking(self) -> None:
    assert not is_destination_unknown(shopify(None), [])
    assert not is_destination_unknown(shopify(None), None)

  def test_never_unknown_with_a_country_or_from_another_platform(self) -> None:
    for order in (shopify("SE"), shopify("DK"), woo(None)):
      assert not is_destination_unknown(order, OSS_PRESET_RULES)


class TestResolveCountryRule:
  rules = (*OSS_PRESET_RULES, NO_VOEC, DE_OWN)

  def test_prefers_the_countrys_own_rule_over_the_catch_all(self) -> None:
    assert resolve_country_rule(self.rules, "DE", 19) is DE_OWN
    assert resolve_country_rule(self.rules, "DK", 25) is OSS_EU

  def test_prefers_an_exact_rate_over_every_rate_with_vat(self) -> None:
    reduced = {**DE_OWN, "vat_rate": 7, "revenue_account": "3014"}
    assert resolve_country_rule([*self.rules, reduced], "DE", 7) is reduced
    assert resolve_country_rule([*self.rules, reduced], "DE", 19) is DE_OWN

  def test_matches_decimal_rates(self) -> None:
    finland = {**DE_OWN, "country": "FI", "vat_rate": 25.5}
    assert resolve_country_rule([finland], "FI", 25.5) is finland

  def test_every_rate_with_vat_never_covers_a_zero_bucket(self) -> None:
    # A VAT-free sale to another EU country (B2B) is not an OSS sale.
    assert resolve_country_rule(OSS_PRESET_RULES, "DE", 0) is None

  def test_a_country_outside_the_eu_takes_the_non_eu_catch_all(self) -> None:
    assert resolve_country_rule(self.rules, "US", 0) is EXPORT
    # The 0 % export rule does not cover Norway's VOEC VAT; Norway's own rule does.
    assert resolve_country_rule(OSS_PRESET_RULES, "NO", 25) is None
    assert resolve_country_rule(self.rules, "NO", 25) is NO_VOEC


class TestRouteOrderBuckets:
  def test_routes_every_bucket_of_a_covered_order(self) -> None:
    routing = route_order_buckets(shopify("DE"), [bucket(19, 100, 19), bucket(7, 50, 3.5)], OSS_PRESET_RULES)
    assert (routing.country, routing.unrouted_rates) == ("DE", [])
    assert all(route.rule is OSS_EU for route in routing.buckets)

  def test_reports_the_rates_no_rule_covers(self) -> None:
    routing = route_order_buckets(shopify("NO"), [bucket(25, 100, 25), bucket(0, 40, 0)], OSS_PRESET_RULES)
    assert routing.unrouted_rates == [25]
    assert [route.rule for route in routing.buckets] == [None, EXPORT]

  def test_a_bucket_with_tax_needs_a_rule_with_a_vat_account(self) -> None:
    routing = route_order_buckets(shopify("US"), [bucket(10, 100, 10)], [accounts("US", 10, "3105", None)])
    assert routing.unrouted_rates == [10]

  def test_an_order_the_rules_do_not_apply_to_keeps_the_swedish_accounts(self) -> None:
    routing = route_order_buckets(shopify("SE"), B25, OSS_PRESET_RULES)
    assert routing == OrderRouting(None, [BucketRoute(B25[0], None)], [], destination_unknown=False)
    assert uses_swedish_accounts(routing.buckets[0])

  def test_no_country_is_unknown_only_when_the_store_has_rules(self) -> None:
    with_rules = route_order_buckets(shopify(None), B25, OSS_PRESET_RULES)
    # The prefill still shows the Swedish accounts for the user to change.
    assert with_rules == OrderRouting(None, [BucketRoute(B25[0], None)], [], destination_unknown=True)
    assert not route_order_buckets(shopify(None), B25, []).destination_unknown
    assert not route_order_buckets(shopify("DE"), B25, OSS_PRESET_RULES).destination_unknown

  def test_a_swedish_vat_rule_is_the_swedish_accounts(self) -> None:
    routing = route_order_buckets(shopify("DK"), B25, NO_OSS_PRESET_RULES)
    assert routing.unrouted_rates == []
    assert uses_swedish_accounts(routing.buckets[0])
    assert uses_revenue_template(routing.buckets[0])

  def test_the_template_stays_off_a_swedish_rule_with_its_own_account(self) -> None:
    routing = route_order_buckets(shopify("DK"), B25, [swedish("EU", None, "3012")])
    assert uses_swedish_accounts(routing.buckets[0])
    assert not uses_revenue_template(routing.buckets[0])
    assert uses_revenue_template(BucketRoute(B25[0], None))


class TestNothingToShip:
  """An order with nothing to ship (#88)."""

  @staticmethod
  def rule_of(country: str, breakdown: list[dict[str, Any]], rules: Any, **extra: Any) -> Any:
    return route_order_buckets(shopify(country, **({"ships_nothing": True} | extra)), breakdown, rules).buckets[0].rule

  def test_maps_goods_accounts_to_services_accounts(self) -> None:
    assert [services_revenue_account_of(a) for a in ("3105", "3108", "3106", "3013")] == ["3305", "3308", "3106", "3013"]

  def test_a_vat_free_sale_outside_the_eu_books_on_3305(self) -> None:
    routing = route_order_buckets(shopify("US", ships_nothing=True), ZERO, OSS_PRESET_RULES)
    assert routing.unrouted_rates == []
    assert routing.buckets[0].rule == {**EXPORT, "revenue_account": "3305"}
    # The store's saved rule is not changed.
    assert EXPORT["revenue_account"] == "3105"

  @pytest.mark.parametrize("ships_nothing", [False, None])
  def test_an_order_that_ships_or_does_not_say_stays_on_3105(self, ships_nothing: bool | None) -> None:
    assert self.rule_of("US", ZERO, OSS_PRESET_RULES, ships_nothing=ships_nothing) is EXPORT

  def test_oss_stays_on_3106_and_2670(self) -> None:
    assert self.rule_of("DE", [bucket(19, 100, 19)], OSS_PRESET_RULES) is OSS_EU

  def test_a_vat_free_eu_sale_on_3108_books_on_3308(self) -> None:
    goods = accounts("EU", 0, "3108", None)
    assert self.rule_of("DE", ZERO, [goods]) == {**goods, "revenue_account": "3308"}

  def test_voec_books_on_3305_with_its_vat_account(self) -> None:
    assert self.rule_of("NO", B25, [NO_VOEC]) == {**NO_VOEC, "revenue_account": "3305"}

  def test_a_rules_own_account_and_a_sverige_row_stay(self) -> None:
    assert self.rule_of("DE", [bucket(19, 100, 19)], [DE_OWN]) is DE_OWN
    assert self.rule_of("SE", B25, [SE_OWN]) is SE_OWN


class TestSverigeRow:
  """A Sverige row (crm#1449): the reporting store's rules plus the row it asked for."""

  store_rules = (swedish("EU", None, "3011"), EXPORT, SE_OWN)
  order25 = (bucket(25, 75.6, 18.9),)

  def test_books_sweden_on_the_stores_own_account(self) -> None:
    routing = route_order_buckets(shopify("SE"), self.order25, self.store_rules)
    assert (routing.country, routing.unrouted_rates, routing.destination_unknown) == ("SE", [], False)
    assert routing.buckets[0].rule is SE_OWN
    assert uses_swedish_accounts(routing.buckets[0])
    assert not uses_revenue_template(routing.buckets[0])

  def test_the_eu_catch_all_never_books_sweden(self) -> None:
    # is_eu_member_country counts Sweden as a member; the OSS preset must not take it.
    assert resolve_country_rule(OSS_PRESET_RULES, "SE", 25) is None
    assert resolve_country_rule(NO_OSS_PRESET_RULES, "SE", 25) is None
    routing = route_order_buckets(shopify("SE"), self.order25, NO_OSS_PRESET_RULES)
    assert (routing.country, routing.buckets[0].rule) == (None, None)

  def test_a_rate_the_row_does_not_cover_is_never_unrouted(self) -> None:
    se25 = swedish("SE", 25, "3011")
    routing = route_order_buckets(shopify("se"), [bucket(25, 100, 25), bucket(12, 50, 6), bucket(0, 20, 0)], [se25])
    assert (routing.country, routing.unrouted_rates) == ("SE", [])
    assert [route.rule for route in routing.buckets] == [se25, None, None]

  def test_an_order_without_a_country_books_on_the_row(self) -> None:
    domestic = route_order_buckets(shopify(None), self.order25, [SE_OWN])
    assert (domestic.destination_unknown, domestic.buckets[0].rule) == (False, SE_OWN)
    # With rules for abroad it stays unknown; the dialog's editable guess is still the store's Swedish booking.
    sells_abroad = route_order_buckets(shopify(None), self.order25, self.store_rules)
    assert (sells_abroad.destination_unknown, sells_abroad.buckets[0].rule) == (True, SE_OWN)

  def test_ignores_a_row_that_is_not_swedish_vat_and_another_platform(self) -> None:
    routing = route_order_buckets(shopify("SE"), self.order25, [accounts("SE", None, "3106", "2670")])
    assert (routing.country, routing.buckets[0].rule) == (None, None)
    assert route_order_buckets(woo("SE"), self.order25, [SE_OWN]).buckets[0].rule is None

  def test_is_neither_abroad_eu_oss_nor_a_preset(self) -> None:
    assert not is_destination_unknown(shopify(None), [SE_OWN])
    assert [is_eu_rule_country(c) for c in ("SE", "DK")] == [False, True]
    assert not is_oss_rule(SE_OWN)
    assert preset_accounts_for("SE", None) == preset_accounts_for("SE", 25) == {"revenue": None, "vat": None}


class TestSameCountryRules:
  # What Postgres jsonb hands back: keys sorted by length, not in the order the form writes them.
  from_jsonb = [
    {"mode": "accounts", "country": "EU", "vat_rate": None, "vat_account": "2670", "revenue_account": "3106"},
    {"mode": "accounts", "country": "NON_EU", "vat_rate": 0, "vat_account": None, "revenue_account": "3105"},
    {"mode": "swedish", "country": "FI", "vat_rate": 25.5},
  ]
  from_form = (*OSS_PRESET_RULES, swedish("FI", 25.5))

  def test_equal_whatever_the_key_order(self) -> None:
    assert same_country_rules(self.from_form, self.from_jsonb)
    assert same_country_rules(self.from_jsonb, self.from_form)
    assert same_country_rules([], [])

  def test_a_missing_vat_account_is_none(self) -> None:
    without_key = {key: value for key, value in EXPORT.items() if key != "vat_account"}
    assert same_country_rules([EXPORT], [without_key])

  def test_tells_apart_any_change(self) -> None:
    rest = self.from_form[1:]
    for patch in ({"revenue_account": "3013"}, {"vat_account": "2674"}, {"vat_rate": 25}, {"country": "DE"}):
      assert not same_country_rules([{**OSS_EU, **patch}, *rest], self.from_jsonb)
    assert not same_country_rules([swedish("EU"), *rest], self.from_jsonb)
    assert not same_country_rules(rest, self.from_jsonb)
    assert not same_country_rules(self.from_form[::-1], self.from_jsonb)

  def test_compares_a_swedish_rules_own_account(self) -> None:
    own = swedish("EU", None, "3012")
    assert same_country_rules([swedish("EU")], [swedish("EU", None, None)])
    assert not same_country_rules([swedish("EU")], [own])
    assert same_country_rules([own], [{**own}])


class TestPresetAccounts:
  def test_the_oss_pair_export_or_nothing(self) -> None:
    oss, export, none = {"revenue": "3106", "vat": "2670"}, {"revenue": "3105", "vat": None}, {"revenue": None, "vat": None}
    cases = [("EU", None, oss), ("DE", 19, oss), ("NON_EU", 0, export), ("NO", 25, export), ("EU", 0, none)]
    for country, rate, expected in cases:
      assert preset_accounts_for(country, rate) == expected

  @pytest.mark.parametrize(
    ("country", "rate", "field", "refused", "expected"),
    [
      # The preset account instead of the refused one.
      ("EU", None, "revenue_account", "3001", "3106"),
      ("EU", None, "vat_account", "2611", "2670"),
      ("NON_EU", 0, "revenue_account", "3001", "3105"),
      # Never the account that was refused.
      ("EU", None, "revenue_account", "3106", None),
      ("DK", 25, "vat_account", "2670", None),
      ("NON_EU", 0, "revenue_account", "3105", None),
      # Nothing where the presets have no account.
      ("EU", 0, "revenue_account", "3001", None),
      ("NO", 25, "vat_account", "2611", None),
    ],
  )
  def test_the_alternative_a_refusal_names(self, country: str, rate: int | None, field: Any, refused: str, expected: str | None) -> None:
    assert alternative_account_for({"country": country, "vat_rate": rate}, field, refused) == expected

  def test_an_oss_rule_is_an_eu_country_with_vat(self) -> None:
    cases = [("EU", None, True), ("FI", 25.5, True), ("EU", 0, False), ("NO", 25, False), ("NON_EU", None, False)]
    for country, rate, expected in cases:
      assert is_oss_rule({"country": country, "vat_rate": rate}) is expected


def chart_row(account_number: str, account_name: str, **overrides: Any) -> dict[str, Any]:
  return {
    "account_number": account_number,
    "account_name": account_name,
    "account_class": int(account_number[0]),
    "is_active": True,
    "default_vat_rate": None,
    "default_vat_treatment": None,
    "vat_box": None,
    **overrides,
  }


BAS_CHART = (
  chart_row("3001", "Försäljning inom Sverige, 25 % moms"),
  chart_row("3105", "Försäljning varor till land utanför EU"),
  chart_row("3106", "Försäljning varor till annat EU-land, momspliktig", default_vat_treatment="oss"),
  chart_row("3108", "Försäljning varor till annat EU-land, momsfri"),
  chart_row("2611", "Utgående moms på försäljning inom Sverige, 25 %"),
  chart_row("2670", "Utgående moms på försäljning inom EU, OSS"),
  chart_row("2890", "Övriga kortfristiga skulder"),
  chart_row("2690", "Övriga skulder avseende punktskatter", vat_box="10"),
  chart_row("1930", "Företagskonto"),
)


def problems(rules: Any, *extra: dict[str, Any]) -> list[tuple[Any, ...]]:
  """Each problem as (index, field, code) with its account and box when it has them."""
  chart = {row["account_number"]: row for row in (*BAS_CHART, *extra)}
  return [tuple(problem.values()) for problem in country_rule_problems(rules, chart)]


def revenue_problem(code: str, *rest: str) -> list[tuple[Any, ...]]:
  return [(0, "revenue_account", code, *rest)]


class TestCountryRuleProblems:
  def test_accepts_both_presets_and_a_voec_row(self) -> None:
    for rules in (OSS_PRESET_RULES, NO_OSS_PRESET_RULES, [NO_VOEC]):
      assert problems(rules) == []

  @pytest.mark.parametrize("country", ["NON_EU", "DE"])
  def test_refuses_a_foreign_sale_on_a_swedish_sales_account(self, country: str) -> None:
    assert problems([accounts(country, 0, "3001", None)]) == revenue_problem("revenue_counts_as_swedish", "3001", "05")

  def test_refuses_an_oss_sale_on_an_account_in_any_ruta(self) -> None:
    # 3108 is ruta 35 (EU B2B, VAT-free): right for 0 %, wrong for OSS.
    assert problems([accounts("EU", None, "3108", "2670")]) == revenue_problem("revenue_in_declaration", "3108", "35")
    assert problems([accounts("EU", 0, "3108", None)]) == []
    # Ruta 05 is a Swedish VAT sale: its own code, whose copy names both ways out (crm#1449).
    assert problems([accounts("DK", None, "3001", "2670")]) == revenue_problem("revenue_swedish_vat_on_eu", "3001", "05")

  def test_sends_swedish_vat_on_own_accounts_to_svensk_moms(self) -> None:
    own = chart_row(
      "3012", "Försäljning varor till privatpersoner i annat EU-land, 25 % svensk moms", default_vat_rate=0.25, default_vat_treatment="standard_25"
    )
    # One problem for the row: 2611 is right for the sale.
    assert problems([accounts("EU", None, "3012", "2611")], own) == revenue_problem("revenue_swedish_vat_on_eu", "3012", "05")
    assert problems([swedish("EU", None, "3012")], own) == []

  @pytest.mark.parametrize(
    ("treatment", "box", "code"),
    [
      ("reverse_charge_eu_goods", "35", "revenue_in_declaration"),
      ("standard_25", "05", "revenue_swedish_vat_on_eu"),
      ("exempt", "42", "revenue_in_declaration"),
    ],
  )
  def test_refuses_a_preset_3106_whose_vat_code_puts_it_in_a_ruta(self, treatment: str, box: str, code: str) -> None:
    row = chart_row("3106", "Försäljning varor till annat EU-land, momspliktig", default_vat_treatment=treatment)
    assert problems(OSS_PRESET_RULES, row) == revenue_problem(code, "3106", box)

  def test_refuses_a_box_for_the_wrong_side_of_the_eu_border(self) -> None:
    assert problems([accounts("NON_EU", 0, "3108", None)]) == revenue_problem("revenue_box_wrong_region", "3108", "35")
    assert problems([accounts("DE", 0, "3105", None)]) == revenue_problem("revenue_box_wrong_region", "3105", "36")

  def test_keeps_vat_owed_abroad_off_accounts_the_declaration_reads(self) -> None:
    rules = [accounts("DK", None, "3106", "2611"), accounts("NO", 25, "3105", "2690"), accounts("FI", None, "3106", "2650")]
    found = problems(rules, chart_row("2650", "Redovisningskonto för moms"))
    assert [(p[0], p[2]) for p in found] == [(i, "vat_account_in_declaration") for i in range(3)]

  def test_needs_a_class_2_vat_account_when_the_rule_covers_vat(self) -> None:
    assert problems([accounts("NO", 25, "3105", None)]) == [(0, "vat_account", "vat_account_required")]
    assert problems([accounts("NO", 25, "3105", "1930")]) == [(0, "vat_account", "vat_account_class", "1930")]

  def test_names_accounts_that_are_missing_or_inactive(self) -> None:
    inactive = chart_row("3013", "Försäljning OSS Tyskland", is_active=False)
    assert problems([DE_OWN], inactive) == [(0, "revenue_account", "account_unknown", "3013"), (0, "vat_account", "account_unknown", "2674")]

  def test_checks_the_country_sweden_and_duplicates(self) -> None:
    found = problems([accounts(country, None, "3106", "2670") for country in ("XX", "SE", "DK", "DK")])
    assert [(p[0], p[2]) for p in found] == [(0, "country_invalid"), (1, "country_sweden"), (3, "duplicate")]

  def test_allows_swedish_accounts_only_for_the_eu_and_swedish_rates(self) -> None:
    found = problems([swedish("NO"), swedish("DE", 19)])
    assert [(p[0], p[2]) for p in found] == [(0, "swedish_outside_eu"), (1, "swedish_rate")]


class TestSwedishRuleOwnAccount:
  chart = (
    chart_row("3012", "Försäljning varor EU-konsumenter", default_vat_rate=0.25, default_vat_treatment="standard_25"),
    chart_row("3022", "Försäljning livsmedel EU-konsumenter", default_vat_rate=0.12, default_vat_treatment="standard_12"),
    chart_row("3990", "Övriga ersättningar och intäkter"),
  )

  def test_accepts_a_ruta_05_account(self) -> None:
    for rules in ([swedish("EU", None, "3012")], [swedish("EU", 25, "3012"), swedish("EU", 12, "3022")], [swedish("EU", 25, "3001")]):
      assert problems(rules, *self.chart) == []

  @pytest.mark.parametrize(
    ("rate", "account", "box"),
    # 3106 has VAT code OSS, outside the declaration; 3990 has nothing to infer a rate from.
    [(12, "3012", ("05",)), (None, "3108", ("35",)), (None, "3106", ()), (None, "3990", ())],
  )
  def test_refuses_an_account_outside_ruta_05_or_with_another_rate(self, rate: int | None, account: str, box: tuple[str, ...]) -> None:
    assert problems([swedish("EU", rate, account)], *self.chart) == revenue_problem("swedish_revenue_vat_code", account, *box)

  @pytest.mark.parametrize(
    ("rate", "account", "code"),
    [(None, "3019", "account_unknown"), (None, "2611", "revenue_account_class"), (0, "3012", "swedish_revenue_zero_rate")],
  )
  def test_needs_an_active_class_3_account_and_a_rate_with_vat(self, rate: int | None, account: str, code: str) -> None:
    assert problems([swedish("EU", rate, account)], *self.chart) == revenue_problem(code, account)

  def test_stays_out_of_the_oss_accounts(self) -> None:
    assert oss_revenue_accounts([swedish("EU", None, "3012")]) == []


class TestSverigeRowChecks:
  own = chart_row("3011", "Försäljning varor till privatpersoner i Sverige, 25 % moms", default_vat_rate=0.25, default_vat_treatment="standard_25")

  def test_accepts_a_ruta_05_account_or_the_default(self) -> None:
    for rules in ([SE_OWN], [swedish("SE", 25, "3011"), swedish("SE", 12)], [*NO_OSS_PRESET_RULES, SE_OWN]):
      assert problems(rules, self.own) == []

  def test_refuses_own_accounts_a_foreign_rate_and_a_wrong_account(self) -> None:
    assert problems([accounts("SE", None, "3011", "2611")], self.own) == [(0, "country", "country_sweden")]
    assert problems([swedish("SE", 19)], self.own) == [(0, "vat_rate", "swedish_rate")]
    assert problems([swedish("SE", 12, "3011")], self.own) == revenue_problem("swedish_revenue_vat_code", "3011", "05")
    assert problems([swedish("SE", None, "3106")], self.own) == revenue_problem("swedish_revenue_vat_code", "3106")

  def test_stays_out_of_the_oss_accounts(self) -> None:
    assert oss_revenue_accounts([SE_OWN]) == []


def test_the_declaration_reads_the_ruta_map_an_override_and_the_clearing_account() -> None:
  cases = [("2611", None, True), ("2699", "30", True), ("2650", None, True), ("2670", None, False)]
  for number, vat_box, expected in cases:
    assert vat_account_in_swedish_declaration({"account_number": number, "vat_box": vat_box}) is expected


def test_oss_revenue_accounts_are_those_of_eu_rules_that_cover_vat() -> None:
  assert oss_revenue_accounts([*OSS_PRESET_RULES, DE_OWN, accounts("EU", 0, "3108", None), swedish("DK")]) == ["3106", "3013"]
