"""The server-side checks of webshop country rules (src/lib/webshop-orders/country-rule-checks.ts, ported early by
webshops.api.01), run by the settings route. A chart row is a chart_of_accounts row with account_number, account_name,
account_class, is_active, default_vat_rate, default_vat_treatment and vat_box; a problem names the rule by `index`."""

from collections.abc import Mapping, Sequence
from typing import Any, Literal, NotRequired, TypedDict

from api.accounts.account_roles import PINNED_JURISDICTION, resolve_account_role
from api.reports.vat_revenue_accounts import resolve_effective_vat_rate, resolve_revenue_declaration_box
from api.vat.account_vat_box import is_account_vat_box
from api.vat.country_codes import is_assigned_country_code
from api.vat.moms_box_mapping import MomsBox, get_box_for_account
from api.webshop_orders.country_routing import (
  COUNTRY_SCOPE_EU,
  COUNTRY_SCOPE_NON_EU,
  COUNTRY_SWEDEN,
  SWEDISH_RULE_RATES,
  CountryRule,
  is_eu_rule_country,
  is_oss_rule,
  rule_covers_vat,
  same_vat_rate,
)

type ChartRow = Mapping[str, Any]
type CountryRuleField = Literal["country", "vat_rate", "revenue_account", "vat_account"]
type CountryRuleProblemCode = Literal[
  "platform_unsupported",
  "country_invalid",
  "country_sweden",
  "duplicate",
  "swedish_outside_eu",
  "swedish_rate",
  "swedish_revenue_zero_rate",
  "swedish_revenue_vat_code",
  "account_unknown",
  "revenue_account_class",
  "revenue_counts_as_swedish",
  "revenue_in_declaration",
  "revenue_swedish_vat_on_eu",
  "revenue_box_wrong_region",
  "vat_account_required",
  "vat_account_class",
  "vat_account_in_declaration",
]


class CountryRuleProblem(TypedDict):
  index: int
  field: CountryRuleField
  code: CountryRuleProblemCode
  account: NotRequired[str]
  box: NotRequired[MomsBox]


# Öresavrundning: the residual line the bulk guard finds structurally.
_ROUNDING_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "rounding")
# The momsredovisning clearing account; it nets the declaration.
_VAT_CLEARING_ACCOUNT = resolve_account_role(PINNED_JURISDICTION, "vat_settlement")
# Boxes that hold the base of sales taxed in Sweden, of sales to other EU countries, and of sales outside the EU.
_DOMESTIC_SALES_BOXES = ("05", "06", "07", "08")
_EU_SALES_BOXES = ("35", "38", "39")
_NON_EU_SALES_BOXES = ("36", "40")


def _problem(index: int, field: CountryRuleField, code: CountryRuleProblemCode, account: str | None = None, box: MomsBox | None = None) -> CountryRuleProblem:
  problem: CountryRuleProblem = {"index": index, "field": field, "code": code}
  if account is not None:
    problem["account"] = account
  if box is not None:
    problem["box"] = box
  return problem


def vat_account_in_swedish_declaration(row: ChartRow) -> bool:
  """vatAccountInSwedishDeclaration: whether the Swedish momsdeklaration reads a VAT account: a 26xx account in the BAS ruta
  map, one with a momsruta override, or the 2650 clearing account. VAT owed abroad (OSS, VOEC) must sit on an account it
  does not read, or the declaration and the VAT settlement would treat it as Swedish VAT."""
  number = row["account_number"]
  return number == _VAT_CLEARING_ACCOUNT or is_account_vat_box(row["vat_box"]) or get_box_for_account(number) is not None


def _swedish_revenue_problem(vat_rate: Any, account: str, chart: Mapping[str, ChartRow]) -> tuple[CountryRuleProblemCode, MomsBox | None] | None:
  """What is wrong with the own revenue account of a 'swedish' rule, or None. The sale keeps Swedish VAT, so its net must
  land in ruta 05. A rule for one rate also needs an account whose momssats is that rate; a rule for every rate takes any
  ruta 05 account: ruta 05 holds the base of all three rates, and rutor 10-12 follow the VAT lines."""
  if not rule_covers_vat(vat_rate):
    return "swedish_revenue_zero_rate", None
  revenue = chart.get(account)
  if revenue is None or not revenue["is_active"]:
    return "account_unknown", None
  if revenue["account_class"] != 3 or account == _ROUNDING_ACCOUNT:
    return "revenue_account_class", None
  box = resolve_revenue_declaration_box(revenue)
  rate = resolve_effective_vat_rate(revenue)
  rate_fits = vat_rate is None or (rate is not None and same_vat_rate(rate * 100, vat_rate))
  return None if box == "05" and rate_fits else ("swedish_revenue_vat_code", box)


def _revenue_problem(rule: CountryRule, chart: Mapping[str, ChartRow]) -> tuple[CountryRuleProblemCode, MomsBox | None] | None:
  """What is wrong with the revenue account of an 'accounts' rule, or None."""
  account = rule["revenue_account"]
  revenue = chart.get(account)
  if revenue is None or not revenue["is_active"]:
    return "account_unknown", None
  if revenue["account_class"] != 3 or account == _ROUNDING_ACCOUNT:
    return "revenue_account_class", None
  box = resolve_revenue_declaration_box(revenue)
  if box is None:
    return None
  if is_oss_rule(rule):
    # Ruta 05: Swedish VAT on an EU sale (crm#1449), which is a 'swedish' rule: an 'accounts' rule for an EU country with
    # VAT is read as OSS, so it must not carry the sale. Any other box: an OSS sale is declared in the OSS return, never in
    # a ruta. The codes below are for rules OSS does not cover, where the VAT code OSS advice would be wrong.
    return ("revenue_swedish_vat_on_eu" if box == "05" else "revenue_in_declaration"), box
  if box in _DOMESTIC_SALES_BOXES:
    return "revenue_counts_as_swedish", box
  if box in (_NON_EU_SALES_BOXES if is_eu_rule_country(rule["country"]) else _EU_SALES_BOXES):
    return "revenue_box_wrong_region", box
  return None


def _vat_account_problem(rule: CountryRule, chart: Mapping[str, ChartRow], *, swedish_vat_sale: bool) -> tuple[CountryRuleProblemCode, str | None] | None:
  account = rule.get("vat_account")
  if not account:
    return ("vat_account_required", None) if rule_covers_vat(rule["vat_rate"]) else None
  vat = chart.get(account)
  if vat is None or not vat["is_active"]:
    return "account_unknown", account
  if vat["account_class"] != 2:
    return "vat_account_class", account
  # On a Swedish VAT sale the Swedish VAT account is right; the revenue problem already sends the row to a 'swedish' rule.
  if vat_account_in_swedish_declaration(vat) and not swedish_vat_sale:
    return "vat_account_in_declaration", account
  return None


def country_rule_problems(rules: Sequence[CountryRule], chart: Mapping[str, ChartRow]) -> list[CountryRuleProblem]:
  """countryRuleProblems: everything wrong with a rule set, against the company's chart by account number. The checks keep
  each rule inside what the momsdeklaration expects: a sale taxed abroad never feeds a Swedish sales box, OSS sales stay
  out of the declaration entirely, VAT owed abroad never sits on an account the declaration reads, and a sale with Swedish
  VAT (a 'swedish' rule, the only kind Sweden takes) lands in ruta 05."""
  problems: list[CountryRuleProblem] = []
  seen: set[tuple[str, Any]] = set()

  for index, rule in enumerate(rules):
    country, vat_rate, swedish = rule["country"], rule["vat_rate"], rule["mode"] == "swedish"
    if country not in (COUNTRY_SCOPE_EU, COUNTRY_SCOPE_NON_EU) and not is_assigned_country_code(country):
      problems.append(_problem(index, "country", "country_invalid"))
      continue
    # A sale in Sweden carries Swedish VAT: a Sverige row may only choose its sales account (crm#1449).
    if country == COUNTRY_SWEDEN and not swedish:
      problems.append(_problem(index, "country", "country_sweden"))
      continue
    if (country, vat_rate) in seen:
      problems.append(_problem(index, "vat_rate", "duplicate"))
      continue
    seen.add((country, vat_rate))

    if swedish:
      if not is_eu_rule_country(country) and country != COUNTRY_SWEDEN:
        problems.append(_problem(index, "country", "swedish_outside_eu"))
      if vat_rate is not None and not any(same_vat_rate(rate, vat_rate) for rate in SWEDISH_RULE_RATES):
        problems.append(_problem(index, "vat_rate", "swedish_rate"))
      own_account = rule.get("revenue_account")
      if own_account and (found := _swedish_revenue_problem(vat_rate, own_account, chart)):
        problems.append(_problem(index, "revenue_account", found[0], own_account, found[1]))
      continue

    revenue = _revenue_problem(rule, chart)
    if revenue:
      problems.append(_problem(index, "revenue_account", revenue[0], rule["revenue_account"], revenue[1]))
    vat = _vat_account_problem(rule, chart, swedish_vat_sale=revenue is not None and revenue[0] == "revenue_swedish_vat_on_eu")
    if vat:
      problems.append(_problem(index, "vat_account", vat[0], vat[1]))
  return problems


def oss_revenue_accounts(rules: Sequence[CountryRule]) -> list[str]:
  """ossRevenueAccounts: the revenue accounts that should carry VAT code OSS: those of 'accounts' rules for EU countries that
  cover VAT. Setting it keeps the momsdeklaration from listing them as revenue without a ruta."""
  return list(dict.fromkeys(rule["revenue_account"] for rule in rules if rule["mode"] == "accounts" and is_oss_rule(rule)))
