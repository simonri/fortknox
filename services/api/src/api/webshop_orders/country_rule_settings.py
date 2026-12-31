"""Check a store's country rules against the company's chart and get the chart ready for them, before the settings route
stores them (src/lib/webshop-orders/country-rule-settings.ts, ported early by webshops.api.01)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.bas_reference import get_bas_reference
from api.accounts.ops import attempt, db_message
from api.accounts.usage import get_account_usage_counts
from api.logging import Logger
from api.reports.vat_revenue_accounts import resolve_revenue_declaration_box
from api.vat.moms_box_mapping import ACCOUNT_TO_BOX
from api.webshop_orders import ensure_accounts
from api.webshop_orders.country_routing import COUNTRY_PRESET_ACCOUNTS, OSS_REVENUE_ACCOUNT, CountryRule, services_revenue_account_of
from api.webshop_orders.country_rule_checks import CountryRuleProblem, country_rule_problems, oss_revenue_accounts


@dataclass(frozen=True, slots=True)
class CountryRulesRefused:
  """The rules are not stored: their `problems`, or the database `error` a read or the VAT code update answered."""

  problems: list[CountryRuleProblem] = field(default_factory=list)
  error: DBAPIError | None = None


async def prepare_country_rules(
  session: AsyncSession, company_id: UUID | str, user_id: UUID | str, platform: str, rules: Sequence[CountryRule], log: Logger
) -> CountryRulesRefused | None:
  """prepareCountryRules: None when the rules may be stored.

  - Every account a rule names must exist and fit the rule (country_rule_checks); a preset account the chart lacks is
    checked as the row ensure_country_preset_accounts is about to create.
  - The preset accounts (3106 with VAT code OSS, 2670, 3105) are added when missing, and the services account for a goods
    account a rule names (3305 for 3105, 3308 for 3108), which an order with nothing to ship books instead.
  - An OSS revenue account without a VAT code gets 'oss', so the momsdeklaration keeps it out of every ruta on purpose.
  - The preset OSS account whose VAT code puts it in a ruta gets 'oss' too, but only when the company has never booked on it
    (_unused_preset_oss_account).

  Shopify only: WooCommerce rows store the billing country."""
  if rules and platform != "shopify":
    return CountryRulesRefused([{"index": 0, "field": "country", "code": "platform_unsupported"}])

  accounts: dict[str, None] = {}
  # A 'swedish' rule's own revenue account is read for the checks only, never created: it is the user's account.
  swedish_accounts: list[str] = []
  for rule in rules:
    if rule["mode"] == "swedish":
      swedish_accounts += [rule["revenue_account"]] if rule.get("revenue_account") else []
      continue
    named = (rule["revenue_account"], services_revenue_account_of(rule["revenue_account"]), rule.get("vat_account"))
    accounts |= {account: None for account in named if account}

  scope: dict[str, Any] = {"c": str(company_id)}
  chart: dict[str, Mapping[str, Any]] = {}
  lookup = [*accounts, *swedish_accounts]
  if lookup:
    read = await attempt(
      session,
      """SELECT account_number, account_name, account_class, is_active, default_vat_rate, default_vat_treatment, vat_box
          FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND account_number = ANY(:lookup)""",
      scope | {"lookup": lookup},
    )
    if read.error is not None:
      return CountryRulesRefused(error=read.error)
    chart = {row["account_number"]: row for row in read.rows}

  to_create: list[str] = []
  for account in accounts:
    existing = chart.get(account)
    if (existing and existing["is_active"]) or account not in COUNTRY_PRESET_ACCOUNTS:
      continue
    bas = get_bas_reference(account)
    if bas is None:
      continue
    to_create.append(account)
    chart[account] = (
      {**existing, "is_active": True}
      if existing
      else {
        "account_number": account,
        "account_name": bas["account_name"],
        "account_class": bas["account_class"],
        "is_active": True,
        "default_vat_rate": None,
        "default_vat_treatment": "oss" if account == OSS_REVENUE_ACCOUNT else None,
        "vat_box": None,
      }
    )

  oss_accounts = oss_revenue_accounts(rules)
  try:
    preset_to_oss = await _unused_preset_oss_account(session, company_id, oss_accounts, chart)
  except DBAPIError as error:
    return CountryRulesRefused(error=error)
  if preset_to_oss:
    chart[OSS_REVENUE_ACCOUNT] = preset_to_oss

  problems = country_rule_problems(rules, chart)
  if problems:
    return CountryRulesRefused(problems)

  await ensure_accounts.ensure_country_preset_accounts(session, company_id, user_id, to_create, log)

  if preset_to_oss:
    # The row ensure_country_preset_accounts creates: VAT code OSS and no Swedish momssats. Fatal, unlike the update below:
    # the rules passed only as if the account had VAT code OSS.
    updated = await attempt(
      session,
      """UPDATE chart_of_accounts SET default_vat_treatment = 'oss', default_vat_rate = NULL
          WHERE company_id = CAST(:c AS uuid) AND account_number = :account""",
      scope | {"account": OSS_REVENUE_ACCOUNT},
    )
    if updated.error is not None:
      return CountryRulesRefused(error=updated.error)

  untreated = [a for a in oss_accounts if a in chart and not chart[a]["default_vat_treatment"] and a not in ACCOUNT_TO_BOX]
  if untreated:
    marked = await attempt(
      session,
      """UPDATE chart_of_accounts SET default_vat_treatment = 'oss'
          WHERE company_id = CAST(:c AS uuid) AND account_number = ANY(:untreated) AND default_vat_treatment IS NULL""",
      scope | {"untreated": untreated},
    )
    # Not fatal: the rule still keeps the sale out of ruta 05, the declaration only lists the account without a ruta.
    if marked.error is not None:
      log.warning("could not set VAT code OSS on revenue accounts", error=db_message(marked.error))
  return None


async def _unused_preset_oss_account(
  session: AsyncSession, company_id: UUID | str, oss_accounts: Sequence[str], chart: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any] | None:
  """unusedPresetOssAccount: the preset OSS account (3106) as it will be once it gets VAT code OSS, when that change is safe
  to make on the user's behalf; None otherwise. Safe means: an OSS rule names it, its current VAT code puts it in a ruta (the
  rule would otherwise be refused), and the company has no journal line on it in any entry status, so no momsdeklaration has
  ever read its VAT code. An account with history, or one the user typed, is never changed here."""
  row = chart.get(OSS_REVENUE_ACCOUNT)
  if OSS_REVENUE_ACCOUNT not in oss_accounts or row is None:
    return None
  if row["default_vat_treatment"] == "oss" or resolve_revenue_declaration_box(row) is None:
    return None
  async with session.begin_nested():
    usage = await get_account_usage_counts(session, UUID(str(company_id)))
  if any(count["account_number"] == OSS_REVENUE_ACCOUNT and count["usage_count"] > 0 for count in usage):
    return None
  return {**row, "default_vat_treatment": "oss", "default_vat_rate": None}
