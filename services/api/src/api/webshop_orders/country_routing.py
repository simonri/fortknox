"""Account rules by destination country for webshop orders (src/lib/webshop-orders/country-routing.ts, ported early by
webshops.api.01): webshop_store_settings.country_account_rules.

A Danish or Norwegian order at 25 % must not book as Swedish sales on 3001 and Swedish output VAT on 2611 (crm#1032).
Shopify rows carry the country the sale is taxed in: the destination of a goods order, the billing country of an order
with nothing to ship (#98). These rules turn country plus rate into the accounts, and an order with nothing to ship books
the services account where a rule names a goods account (services_revenue_account_of).

Sweden takes one kind of rule, Swedish VAT on the store's own sales account (crm#1449). That Sverige row is the store's
Swedish booking, for every order the rules do not route abroad: one shipped to Sweden and one without a country. No
catch-all covers Sweden, and without the row such orders keep the default Swedish accounts.

One resolver for every door: build_order_booking reads it. Shopify only: WooCommerce rows store the BILLING country, which
does not say where the goods went. A rule is a stored WebshopCountryAccountRule, `order` a webshop_orders row."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.bookkeeping.service import get_revenue_account
from api.money import Number, to_double
from api.vat.eu_countries import is_eu_member_country

type CountryRule = Mapping[str, Any]

# Catch-all scopes: every EU country, and every country outside the EU, without a rule of its own.
COUNTRY_SCOPE_EU = "EU"
COUNTRY_SCOPE_NON_EU = "NON_EU"
# Sweden: its rule books with Swedish VAT ('swedish') and no catch-all covers it.
COUNTRY_SWEDEN = "SE"

# OSS sales (BAS 2026 3106 Försäljning varor till annat EU-land, momspliktig).
OSS_REVENUE_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "oss_sales")
# OSS output VAT (BAS 2026 2670 Utgående moms på försäljning inom EU, OSS).
OSS_VAT_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "oss_output_vat")
# Export of goods (BAS 2026 3105 Försäljning varor till land utanför EU, ruta 36).
EXPORT_REVENUE_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "export_goods_sales")

# The services account for each goods account of a sale taxed outside Sweden, from the one treatment-to-account resolver:
# export 3105 (ruta 36) to 3305 (ruta 40), EU 3108 (ruta 35) to 3308 (ruta 39).
SERVICES_ACCOUNT_BY_GOODS_ACCOUNT: dict[str, str] = {
  get_revenue_account(treatment, options={"goods": True}): get_revenue_account(treatment, options={"goods": False})
  for treatment in ("export", "reverse_charge")
}

# The accounts the presets name, and the services accounts an order with nothing to ship books instead of a goods account a
# rule names. The settings route adds a missing one to the chart (ensure_country_preset_accounts).
COUNTRY_PRESET_ACCOUNTS: tuple[str, ...] = (OSS_REVENUE_ACCOUNT, OSS_VAT_ACCOUNT, EXPORT_REVENUE_ACCOUNT, *SERVICES_ACCOUNT_BY_GOODS_ACCOUNT.values())

# "We report OSS": EU orders with VAT book on 3106/2670, outside the momsdeklaration; VAT-free orders outside the EU as
# export on 3105. Norway through VOEC has no preset: its VAT is a debt to Norway on an account the company picks.
_EXPORT_PRESET: CountryRule = MappingProxyType(
  {"country": COUNTRY_SCOPE_NON_EU, "vat_rate": 0, "mode": "accounts", "revenue_account": EXPORT_REVENUE_ACCOUNT, "vat_account": None}
)
OSS_PRESET_RULES: tuple[CountryRule, ...] = (
  MappingProxyType({"country": COUNTRY_SCOPE_EU, "vat_rate": None, "mode": "accounts", "revenue_account": OSS_REVENUE_ACCOUNT, "vat_account": OSS_VAT_ACCOUNT}),
  _EXPORT_PRESET,
)
# "We charge Swedish VAT on EU sales" (below the distance-selling threshold): EU orders book like Swedish sales. A 'swedish'
# rule may name its own revenue account (a ruta 05 account); the output VAT stays on the Swedish account for the rate.
NO_OSS_PRESET_RULES: tuple[CountryRule, ...] = (MappingProxyType({"country": COUNTRY_SCOPE_EU, "vat_rate": None, "mode": "swedish"}), _EXPORT_PRESET)

# The Swedish VAT rates a 'swedish' rule may name (percent).
SWEDISH_RULE_RATES = (25, 12, 6, 0)


def services_revenue_account_of(account: str) -> str:
  """servicesRevenueAccountOf: the account a rule's revenue account books an order with nothing to ship on: the services
  account for a goods account of a sale abroad (3105 to 3305, 3108 to 3308), any other account unchanged."""
  return SERVICES_ACCOUNT_BY_GOODS_ACCOUNT.get(account, account)


def same_vat_rate(a: Number, b: Number) -> bool:
  """sameVatRate: rates are stored as percentages with at most two decimals (25.5)."""
  return abs(to_double(a) - to_double(b)) < 0.005


def rule_covers_vat(vat_rate: Number | None) -> bool:
  """ruleCoversVat: whether a rule for this rate covers buckets that carry VAT (any rate, or one above 0 %)."""
  return vat_rate is None or to_double(vat_rate) > 0


def country_scope_of(country: str) -> str:
  """countryScopeOf: the catch-all scope a country falls under when it has no rule of its own."""
  return COUNTRY_SCOPE_EU if is_eu_member_country(country) else COUNTRY_SCOPE_NON_EU


def is_eu_rule_country(country: str) -> bool:
  """isEuRuleCountry: another EU country or the EU catch-all. Not Sweden, which is_eu_member_country counts as a member:
  OSS and distance selling are about sales to the other EU countries."""
  return country == COUNTRY_SCOPE_EU or (country not in (COUNTRY_SCOPE_NON_EU, COUNTRY_SWEDEN) and is_eu_member_country(country))


def is_oss_rule(rule: CountryRule) -> bool:
  """isOssRule: whether a rule books OSS sales: an EU country or the EU catch-all, on buckets with VAT."""
  return is_eu_rule_country(rule["country"]) and rule_covers_vat(rule["vat_rate"])


def preset_accounts_for(country: str, rate: Number | None) -> dict[str, str | None]:
  """presetAccountsFor: the accounts the presets give a destination and rate: the OSS pair for an EU destination with VAT,
  export (3105) outside the EU. Norway's VOEC VAT account has no default, a 0 % EU sale none (EU B2B is a treatment the
  user must name), nor does Sweden: its rule books with Swedish VAT."""
  if country == COUNTRY_SWEDEN:
    return {"revenue": None, "vat": None}
  if is_eu_rule_country(country):
    return {"revenue": OSS_REVENUE_ACCOUNT, "vat": OSS_VAT_ACCOUNT} if rule_covers_vat(rate) else {"revenue": None, "vat": None}
  return {"revenue": EXPORT_REVENUE_ACCOUNT, "vat": None}


def alternative_account_for(rule: CountryRule, field: Literal["revenue_account", "vat_account"], refused: str | None) -> str | None:
  """alternativeAccountFor: the account a refused rule's copy may name instead: the preset account for the same field, and
  never the refused account itself. None when there is no account to name."""
  account = preset_accounts_for(rule["country"], rule["vat_rate"])["revenue" if field == "revenue_account" else "vat"]
  return account if account and account != refused else None


def _canonical_rule(rule: CountryRule) -> tuple[Any, ...]:
  """One rule as a fixed tuple, a missing account read as none."""
  head = (rule["country"], rule["vat_rate"], rule["mode"])
  if rule["mode"] == "swedish":
    return (*head, rule.get("revenue_account") or None)
  return (*head, rule["revenue_account"], rule.get("vat_account"))


def same_country_rules(a: Sequence[CountryRule], b: Sequence[CountryRule]) -> bool:
  """sameCountryRules: whether two rule sets say the same thing, rule by rule in order."""
  return [_canonical_rule(rule) for rule in a] == [_canonical_rule(rule) for rule in b]


def _country_of(order: Mapping[str, Any]) -> str:
  return (order.get("customer_country") or "").strip().upper()


def routed_country_of(order: Mapping[str, Any]) -> str | None:
  """routedCountryOf: the country the rules key on, or None when they do not apply: a Shopify row in a known country
  outside Sweden. Orders to Sweden, without a country, or from another platform keep the Swedish booking."""
  country = _country_of(order) if order.get("platform") == "shopify" else ""
  return country if country and country != COUNTRY_SWEDEN else None


def is_destination_unknown(order: Mapping[str, Any], rules: Sequence[CountryRule] | None) -> bool:
  """isDestinationUnknown: a Shopify order without a destination country although its store has saved rules for abroad
  (withheld addresses, a local pickup, a row synced before the country was stored). Such a store has told us it sells
  abroad, so a missing country means unknown, not Sweden: the bulk sweep refuses the order and the single dialog warns. A
  store without such rules (none, or only a Sverige row) keeps the Swedish booking."""
  return order.get("platform") == "shopify" and not _country_of(order) and any(rule["country"] != COUNTRY_SWEDEN for rule in rules or ())


def resolve_country_rule(rules: Sequence[CountryRule], country: str, rate: Number) -> CountryRule | None:
  """resolveCountryRule: the rule for one VAT bucket of an order shipped to `country`: the country's own rule for that exact
  rate, then its rule for every rate with VAT, then the same two steps on the EU / NON_EU catch-all, except for Sweden,
  which only its own rule covers. None when nothing covers it. A rule for "every rate" never covers a 0 % bucket: a
  VAT-free sale abroad (EU B2B, export) is a different treatment and needs its own rule."""
  for scope in (country,) if country == COUNTRY_SWEDEN else (country, country_scope_of(country)):
    scoped = [rule for rule in rules if rule["country"] == scope]
    for rule in scoped:
      if rule["vat_rate"] is not None and same_vat_rate(rule["vat_rate"], rate):
        return rule
    if to_double(rate) > 0:
      for rule in scoped:
        if rule["vat_rate"] is None:
          return rule
  return None


@dataclass(frozen=True, slots=True)
class BucketRoute:
  """A VAT bucket and the rule that books it. No rule means the Swedish accounts: an order the rules do not apply to, or a
  bucket no rule covers."""

  bucket: Mapping[str, Any]
  rule: CountryRule | None


@dataclass(frozen=True, slots=True)
class OrderRouting:
  """`country`: the destination the rules applied to: a country abroad, or Sweden when the Sverige row books a bucket; None
  when they do not apply. `unrouted_rates`: the rates of the buckets no rule covers on an order the rules apply to; the bulk
  sweep refuses such an order, the single dialog prefills those buckets on the Swedish accounts. `destination_unknown`:
  is_destination_unknown."""

  country: str | None
  buckets: list[BucketRoute]
  unrouted_rates: list[Any]
  destination_unknown: bool


def route_order_buckets(order: Mapping[str, Any], breakdown: Sequence[Mapping[str, Any]], rules: Sequence[CountryRule] | None) -> OrderRouting:
  """routeOrderBuckets: route every VAT bucket of an order through the store's country rules. A rule without a VAT account
  does not cover a bucket that carries tax, so that bucket stays unrouted rather than losing its VAT line. An order with
  nothing to ship books a rule's goods account as the services account. An order the rules do not route abroad is never
  unrouted: a Shopify order to Sweden or without a country books each bucket the Sverige row covers on that row, the rest
  on the default Swedish accounts."""
  country = routed_country_of(order)
  if country is None:
    shopify = order.get("platform") == "shopify"
    buckets = []
    for bucket in breakdown:
      rule = resolve_country_rule(rules or (), COUNTRY_SWEDEN, bucket["rate"]) if shopify else None
      # A sale in Sweden always carries Swedish VAT: only a 'swedish' row books it.
      buckets.append(BucketRoute(bucket, rule if rule and rule["mode"] == "swedish" else None))
    return OrderRouting(COUNTRY_SWEDEN if any(route.rule for route in buckets) else None, buckets, [], is_destination_unknown(order, rules))
  buckets, unrouted = [], set()
  for bucket in breakdown:
    rule = resolve_country_rule(rules or (), country, bucket["rate"])
    if rule and rule["mode"] == "accounts" and not rule.get("vat_account") and bucket["tax"] != 0:
      rule = None
    if rule and rule["mode"] == "accounts" and order.get("ships_nothing") is True:
      revenue = services_revenue_account_of(rule["revenue_account"])
      if revenue != rule["revenue_account"]:
        rule = {**rule, "revenue_account": revenue}
    if rule is None:
      unrouted.add(bucket["rate"])
    buckets.append(BucketRoute(bucket, rule))
  return OrderRouting(country, buckets, sorted(unrouted), destination_unknown=False)


def uses_swedish_accounts(route: BucketRoute) -> bool:
  """usesSwedishAccounts: whether a routed bucket books like a Swedish sale: output VAT on the Swedish account for its rate,
  which only a Swedish rate has."""
  return route.rule is None or route.rule["mode"] == "swedish"


def uses_revenue_template(route: BucketRoute) -> bool:
  """usesRevenueTemplate: whether a bucket's revenue line comes from the bulk revenue template (or the default Swedish sales
  account): a Swedish-booked bucket whose 'swedish' rule names no revenue account of its own."""
  return route.rule is None or (route.rule["mode"] == "swedish" and not route.rule.get("revenue_account"))
