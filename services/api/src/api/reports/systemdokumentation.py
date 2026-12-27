"""Systemdokumentation (BFL 5 kap. 11 §, BFNAR 2013:2 kap. 9; port of src/lib/reports/systemdokumentation.ts): kontoplan, samlingsplan,
verifikationsserier, behandlingsregler, access, integrations and archiving, derived from the configuration the system already holds.
load_systemdokumentation_facts reads the company's rows, build_systemdokumentation (pure) turns them into the report.

A side table that cannot be read is reported as not connected, with a warning: failing over it would leave the customer with nothing.
Members, series, bank accounts and vouchers are required: an empty section would be a wrong document, not a degraded one."""

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.api_keys.scope_catalog import API_KEY_SCOPES
from api.bookkeeping.cash_account_voucher_series import cash_account_series_override
from api.bookkeeping.invoice_lines import CASH_PARTIAL_FIRST_DESCRIPTION
from api.bookkeeping.voucher_series_resolver import STANDARD_VOUCHER_SERIES_MAP, resolve_default_series_for_source, voucher_series_label
from api.common.format import intl_decimal
from api.common.port_stub import PortStub
from api.common.public_flags import flag_enabled, is_self_hosted
from api.common.switches.cash_partial_payments_switch import cash_partial_payments_enabled
from api.common.switches.counterparty_setoff_switch import counterparty_setoff_enabled
from api.common.switches.customer_loss_switch import customer_loss_enabled
from api.companies.branding_config import get_branding
from api.invoices import collections as collections_service
from api.reports import system_rules as rules
from api.reports.behandlingshistorik import resolve_user_labels_from_profiles
from api.salary.rows import json_rows
from api.salary.vacation_liability_method import vacation_liability_method_from
from api.settings import settings

log = structlog.get_logger("reports/systemdokumentation")

_HOSTED_APP_URL_HINT = "app.fortknox.example"
_ROLE_ORDER = {"owner": 0, "admin": 1, "member": 2, "viewer": 3, "invoicer": 4}
_SETTINGS_COLUMNS = """entity_type, accounting_method, moms_period, vat_registered, pays_salaries, fiscal_year_start_month, bookkeeping_locked_through,
  auto_lock_period_days, default_voucher_series_per_source_type, voucher_series_labels, ore_rounding, dimensions_enabled, salary_vacation_liability_method,
  salary_calculation_policy"""

# The source types only a rule behind an installation switch writes: described while it can write them, or once it has.
_SWITCHED_SOURCE_TYPES = ("collection_settlement", "customer_loss", "counterparty_setoff")

# Each is connected when it has a row for the company (:c).
_CONNECTIONS = {
  "stripe": "stripe_connections WHERE company_id = :c AND status = 'active'",
  "peppol": "peppol_registrations WHERE company_id = :c AND deregistered_at IS NULL",
  "skatteverket": "skatteverket_company_connections WHERE company_id = :c AND status IN ('partial', 'verified')",
  "shopify": "shopify_connections WHERE company_id = :c AND status = 'active'",
  "woocommerce": "woocommerce_connections WHERE company_id = :c AND status = 'active'",
  "zettle": "zettle_connections WHERE company_id = :c AND status = 'active'",
  "whatsapp": "whatsapp_phone_links WHERE :c IN (default_company_id, last_company_id) AND revoked_at IS NULL",
  "email_inbox": "mail_connections WHERE company_id = :c AND status = 'active'",
  "cloud_backup": "extension_data WHERE company_id = :c AND extension_id = 'cloud-backup'",
}


def _switched_on(facts: Mapping[str, Any], rule: str) -> bool:
  """Its switch is on, or the books hold vouchers only it writes: what was used stays described after the switch is turned off."""
  switched = facts.get("switched_rules") or {}
  return rule in switched.get("switches", ()) or rule in switched.get("vouchers", ())


def _delsystem(facts: Mapping[str, Any]) -> list[dict[str, Any]]:
  stored, connected = facts["settings"] or {}, facts["connections"]
  active = {
    "bank": "bank" in connected,
    "loner": stored.get("pays_salaries") is True,
    "stripe": "stripe" in connected,
    "webbutik": not connected.isdisjoint({"shopify", "woocommerce", "zettle"}),
    "moms": stored.get("vat_registered") is True,
    "dimensioner": stored.get("dimensions_enabled") is True,
  }
  out = [
    {"key": key, "label": label, "description": description, "kontering": kontering, "active": active.get(key, True)}
    for key, label, description, kontering in rules.DELSYSTEM
  ]
  if facts["dimensions"]:
    dimensioner = next(row for row in out if row["key"] == "dimensioner")
    dimensioner["description"] = f"Konteringsrader märks med {', '.join(facts['dimensions'])}; påverkar inte huvudbokföringens saldon"
  return out


def _behandlingsregler(facts: Mapping[str, Any]) -> list[dict[str, str]]:
  stored, in_place = facts["settings"] or {}, rules.RULES_IN_PLACE
  number, rounding, payment = rules.INVOICE_NUMBER_RULES, rules.SUPPLIER_INVOICE_ROUNDING_RULES, rules.SUPPLIER_PAYMENT_RULES
  customer_rounding = (
    "Företagsinställningen avrundar fakturabeloppet till hel krona; skillnaden bokförs på 3740 utan moms."
    if stored.get("ore_rounding") is True
    else "Företagsinställningen är avstängd: kundfakturor avrundas inte till hel krona."
  )
  out = [
    ("Verifikationsnummer", in_place["Verifikationsnummer"]),
    ("Balanskontroll", in_place["Balanskontroll"]),
    ("Fakturanummer, serie", f"{number['serie']} {number['nasta_nummer']}"),
    ("Fakturanummer, unika och i ordning", f"{number['unikt']} {number['ordning']}"),
    ("Fakturanummer, införande", number["andring"]),
    ("Öresavrundning på kundfakturor", customer_rounding),
    ("Öresavrundning på leverantörsfakturor", rounding["val"]),
    ("Öresavrundning, registrering", rounding["registrering"]),
    ("Öresavrundning och moms", f"{rounding['moms']} {rounding['omfattning']}"),
    ("Öresavrundning, kontantmetoden", rounding["betalning_kontantmetoden"]),
    ("Öresavrundning, införande", rounding["historik"]),
    ("Bokslut enligt kontantmetoden", rules.KONTANTMETOD_CUTOFF_RULES),
    ("Leverantörsbetalningens belopp", f"{payment['bankmatchning']} {payment['andring']} {payment['historik']}"),
    ("Moms", in_place["Moms"]),
    ("Bankavstämning", in_place["Bankavstämning"]),
    ("Maskinell och automatisk bokföring", in_place["Maskinell och automatisk bokföring"]),
    ("Valutor", in_place["Valutor"]),
    ("SIE-import", rules.SIE_IMPORT_RULES),
    ("Varor från annat EU-land, registreringsdatum", rules.EU_GOODS_REGISTRATION_DATE_RULE),
  ]
  cash = stored.get("accounting_method") == "cash"
  switched = facts.get("switched_rules") or {}
  if facts.get("collections"):
    out.append(("Påminnelser och inkasso", collections_rule_text(facts["collections"])))
  if cash:
    out.append(("Varor från annat EU-land, kontantmetoden", rules.KONTANTMETOD_EU_GOODS_RULE))
  if (cash and "cash_partial_payments" in switched.get("switches", ())) or "cash_partial_payments" in switched.get("vouchers", ()):
    out.append(("Delbetalningar, kontantmetoden", rules.CASH_PARTIAL_PAYMENT_RULE))
  if _switched_on(facts, "counterparty_setoff"):
    out.append(("Kvittning", rules.COUNTERPARTY_SETOFF_RULE))
  if stored.get("pays_salaries") is True:
    policy = stored.get("salary_calculation_policy")
    percent = isinstance(policy, Mapping) and policy.get("vacation_day_value") == "percent_4_6"
    method = vacation_liability_method_from(stored.get("salary_vacation_liability_method"))
    out.append(("Semesterlöneskuld", rules.vacation_liability_rule_text(method, "percent_4_6" if percent else "daily_divisor")))
  if stored.get("auto_lock_period_days") is not None:
    out.append(
      ("Automatisk låsning", f"Låsdatumet flyttas fram automatiskt {stored['auto_lock_period_days']} dagar efter varje kalendermånads slut."),
    )
  return [{"rubrik": rubrik, "text": rule} for rubrik, rule in out]


def _integrationer(facts: Mapping[str, Any]) -> list[dict[str, Any]]:
  connected = facts["connections"]
  hosted = facts["env"]["hosted"]
  always = {"enable_banking": "bank" in connected, "ai": hosted, "resend": hosted, "riksbanken": True}
  out = [
    {"key": key, "label": label, "description": description, "active": always.get(key, key in connected)} for key, label, description in rules.INTEGRATIONER
  ]
  collections = facts.get("collections")
  if collections:
    out.append(
      {
        "key": "collections",
        "label": f"Påminnelser och inkasso ({collections['display_name']}, via Fortknox Connect)",
        "description": "Fakturor som en användare väljer att lämna över skickas till inkassobolaget, som sköter påminnelser och inkassokrav; ärendenas"
        + " status hämtas tillbaka. Inga uppgifter om företaget lämnade appen förrän en administratör hade godkänt inkassobolagets villkor.",
        "active": collections["state"] == "active",
      }
    )
  return out


def build_systemdokumentation(facts: Mapping[str, Any]) -> dict[str, Any]:
  """The SystemdokumentationReport from the loaded facts."""
  stored: Mapping[str, Any] = facts["settings"] or {}
  names, env, period = stored.get("voucher_series_labels"), facts["env"], facts["period"]

  def series(letter: str) -> dict[str, str]:
    return {"series": letter, "series_label": voucher_series_label(letter, names) or "Egen serie"}

  def label(user_id: str) -> str:
    return facts["labels"].get(user_id, user_id)

  classes = Counter(account["account_class"] for account in facts["accounts"] if account["account_class"] is not None)
  per_source_type = stored.get("default_voucher_series_per_source_type")
  overrides = [(account, cash_account_series_override(account)) for account in facts["cash_accounts"] if account["enabled"]]
  pays_salaries = stored.get("pays_salaries") is True
  return {
    "generated_at": env["generated_at"],
    "app_version": env["app_version"],
    "system": {"name": env["app_name"], "url": env["app_url"], "hosted": env["hosted"]},
    "company": {
      "name": facts["company"]["name"],
      "org_number": facts["company"]["org_number"],
      "entity_type": stored.get("entity_type"),
      "accounting_method": stored.get("accounting_method"),
      "accounting_framework": facts["company"]["accounting_framework"],
      "moms_period": stored.get("moms_period"),
      "vat_registered": stored.get("vat_registered") is True,
      "pays_salaries": pays_salaries,
      "fiscal_year_start_month": stored.get("fiscal_year_start_month"),
    },
    "period": {
      "id": period["id"],
      "name": period["name"],
      "start": period["period_start"],
      "end": period["period_end"],
      "is_closed": period["is_closed"],
      "locked_at": period["locked_at"],
    },
    "kontoplan": {
      "standard": "BAS 2026",
      "accounts": facts["accounts"],
      "class_summary": [{"account_class": account_class, "count": count} for account_class, count in sorted(classes.items())],
      "sie_import_regler": rules.SIE_IMPORT_RULES,
    },
    "delsystem": _delsystem(facts),
    "verifikationsserier": {
      "per_source_type": [
        {"source_type": source_type, "label": rules.SOURCE_TYPE_LABELS_SV[source_type]}
        | series(resolve_default_series_for_source({"default_voucher_series_per_source_type": per_source_type}, source_type))
        for source_type in STANDARD_VOUCHER_SERIES_MAP
        if source_type not in _SWITCHED_SOURCE_TYPES or _switched_on(facts, source_type)
      ],
      "cash_account_overrides": [
        {"account_name": account["name"] if account["name"] is not None else account["ledger_account"], "ledger_account": account["ledger_account"]}
        | series(letter)
        for account, letter in overrides
        if letter
      ],
      "sequences": [
        series(row["voucher_series"]) | {"last_number": row["last_number"]} for row in sorted(facts["sequences"], key=lambda row: row["voucher_series"])
      ],
      "ordning": list(rules.VOUCHER_SERIES_RULES["ordning"]),
      "undantag": list(rules.VOUCHER_SERIES_RULES["undantag"]),
    },
    "behandlingsregler": _behandlingsregler(facts),
    "rattelse_och_las": {
      "lock_date": stored.get("bookkeeping_locked_through"),
      "auto_lock_period_days": stored.get("auto_lock_period_days"),
      "rules": list(rules.CORRECTION_AND_LOCK_RULES),
    },
    "behorigheter": {
      "mfa_required": env["mfa_required"],
      "members": [
        {"role": member["role"], "label": label(member["user_id"]), "joined_at": member["joined_at"]}
        for member in sorted(facts["members"], key=lambda member: (_ROLE_ORDER[member["role"]], member["joined_at"]))
      ],
      "api_keys": [
        {
          "name": key["name"],
          "key_prefix": key["key_prefix"],
          "owner_label": label(key["user_id"]),
          "scopes": [API_KEY_SCOPES[scope]["label"] if scope in API_KEY_SCOPES else scope for scope in key["scopes"] or []],
          "created_at": key["created_at"],
          "last_used_at": key["last_used_at"],
          "unattended_commit_limit": key["unattended_commit_limit"],
        }
        for key in sorted(facts["api_keys"], key=lambda key: key["created_at"])
      ],
    },
    "integrationer": _integrationer(facts),
    "arkivering": {
      **{key: rules.ARCHIVE_RULES[key] for key in ("lagringsregel", "format", "integritetskontroll", "lagringsplats")},
      "behandlingshistorik": f"{rules.BEHANDLINGSHISTORIK_RULES['beskrivning']} {rules.BEHANDLINGSHISTORIK_RULES['rapport']}.",
    },
  }


def collections_rule_text(connection: Mapping[str, Any]) -> str:
  """collectionsRuleText: the rules a live collections connection applies, as stored on it."""
  fixed = rules.COLLECTIONS_RULES
  minimum = intl_decimal(connection["minimum_amount"], locale="sv-SE", minimum_fraction_digits=0, maximum_fraction_digits=2)
  first_step = "inkassokrav" if connection["default_start_step"] == "collection" else "påminnelse"
  clearing, fee_since, interest = connection["clearing_account"], connection["reminder_fee_terms_since"], connection["late_interest_percent"]
  interest_since = connection["late_interest_agreed_since"]
  automatic = connection["auto_book_collected_payments"] or connection["auto_book_settlements"]
  return " ".join(
    [
      f"Fakturor lämnas till inkassobolaget först när en användare väljer det för fakturan, från {minimum} kr; första steget är {first_step}.",
      *fixed[:6],
      f"Påminnelseavgift begärs bara för fakturor utfärdade från och med {fee_since}, då företagets villkor anger den."
      if fee_since
      else "Ingen påminnelseavgift begärs: företaget har inte angett att den är avtalad.",
      f"Avtalad dröjsmålsränta {intl_decimal(interest, locale='sv-SE')} procent för företagskunder på fakturor från och med {interest_since};"
      + " annars räntelagens ränta."
      if interest is not None and interest_since
      else "Dröjsmålsränta enligt räntelagen.",
      f"Inbetalningar som inkassobolaget tar emot bokförs på konto {clearing} och utbetalningar från inkassobolaget på konto"
      + f" {connection['payout_account']}, {'delvis automatiskt' if automatic else 'efter att en användare har godkänt varje bokföring'}.",
      *fixed[6:8],
      "En inbetalning som inkassobolaget tagit emot på en faktura som är bokförd som konstaterad kundförlust bokförs i stället som återvunnen"
      + f" kundförlust (konto 3950 och den utgående momsen redovisas på nytt) mot konto {clearing}, alltid efter att en användare har godkänt den, med"
      + " betalningsunderlaget som underlag; fakturan förblir en kundförlust, och bokföringen rättas på samma sätt under Avräkningar.",
      *fixed[8:],
    ]
  )


async def _optional(session: AsyncSession, company_id: UUID | str, what: str, statement: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  found = await attempt(session, statement, dict(params))
  if found.error is not None:
    log.warning("systemdokumentation optional read failed", companyId=str(company_id), what=what, error=db_message(found.error))
    return []
  return json_rows(found)


async def _required(session: AsyncSession, what: str, statement: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
  found = await attempt(session, statement, dict(params))
  if found.error is not None:
    raise RuntimeError(f"Kunde inte hämta {what}: {db_message(found.error)}")
  return json_rows(found)


def _collections_enabled() -> bool:
  try:
    return collections_service.read_collections_env().enabled
  except PortStub:
    return False


async def load_systemdokumentation_facts(
  session: AsyncSession, company_id: UUID | str, period_id: str, *, app_version: str | None = None, now: datetime | None = None
) -> dict[str, Any] | None:
  """The company's configuration; None when the räkenskapsår is not the company's. The API keys are the active ones bound to this
  company and held by its members: a byrå member's key for another client is that client's business."""
  c = {"c": company_id}
  in_period = c | {"p": period_id}
  periods = await _required(
    session, "räkenskapsår", "SELECT id, name, period_start, period_end, is_closed, locked_at FROM fiscal_periods WHERE id = :p AND company_id = :c", in_period
  )
  if not periods:
    return None
  companies = await _optional(session, company_id, "companies", "SELECT name, org_number, accounting_framework FROM companies WHERE id = :c", c)
  stored = await _optional(session, company_id, "company_settings", f"SELECT {_SETTINGS_COLUMNS} FROM company_settings WHERE company_id = :c", c)
  accounts = await _required(
    session,
    "kontoplanen",
    "SELECT account_number, account_name, account_class, sru_code FROM chart_of_accounts WHERE company_id = :c AND is_active = true ORDER BY account_number",
    c,
  )
  sequences = await _required(
    session, "verifikationsserier", "SELECT voucher_series, last_number FROM voucher_sequences WHERE company_id = :c AND fiscal_period_id = :p", in_period
  )
  cash_accounts = await _required(
    session, "bankkonton", "SELECT name, ledger_account, voucher_series, source, enabled FROM cash_accounts WHERE company_id = :c", c
  )
  members = await _required(session, "medlemmar", "SELECT user_id, role, joined_at FROM company_members WHERE company_id = :c", c)
  dimensions = await _optional(
    session, company_id, "dimensions", "SELECT name FROM dimensions WHERE company_id = :c AND is_active = true ORDER BY sie_dim_no", c
  )
  connections = {key for key, source in _CONNECTIONS.items() if await _optional(session, company_id, source.split()[0], f"SELECT 1 FROM {source} LIMIT 1", c)}
  if any(account["enabled"] and account["source"] == "enable_banking" for account in cash_accounts):
    connections.add("bank")
  collections = await _optional(
    session,
    company_id,
    "collection_connections",
    """
      SELECT display_name, state, minimum_amount, default_start_step, reminder_fee_terms_since, late_interest_percent, late_interest_agreed_since,
             clearing_account, payout_account, auto_book_collected_payments, auto_book_settlements
      FROM collection_connections WHERE company_id = :c AND state <> 'disconnected' LIMIT 1
    """,
    c,
  )
  # A draft is no voucher.
  [written] = await _required(
    session,
    "verifikationer",
    """
      SELECT coalesce(bool_or(source_type = 'collection_settlement'), false) AS collection_settlement,
             coalesce(bool_or(source_type = 'customer_loss'), false) AS customer_loss,
             coalesce(bool_or(source_type = 'invoice_cash_payment'), false) AS cash_partial_payments,
             coalesce(bool_or(source_type = 'counterparty_setoff'), false) AS counterparty_setoff
      FROM journal_entries
      WHERE company_id = :c AND status <> 'draft'
        AND (source_type IN ('collection_settlement', 'customer_loss', 'counterparty_setoff')
             OR (source_type = 'invoice_cash_payment' AND starts_with(description, :partial)))
    """,
    c | {"partial": CASH_PARTIAL_FIRST_DESCRIPTION},
  )
  switches = {
    "cash_partial_payments": cash_partial_payments_enabled(),
    "collection_settlement": _collections_enabled(),
    "customer_loss": customer_loss_enabled(),
    "counterparty_setoff": counterparty_setoff_enabled(),
  }
  member_ids = [member["user_id"] for member in members]
  api_keys = await _optional(
    session,
    company_id,
    "api_keys",
    """
      SELECT name, key_prefix, user_id, scopes, created_at, last_used_at, unattended_commit_limit FROM api_keys
      WHERE company_id = :c AND user_id = ANY(CAST(:members AS uuid[])) AND revoked_at IS NULL
    """,
    c | {"members": member_ids},
  )
  branding = get_branding()
  mfa_required = flag_enabled(settings.REQUIRE_MFA)
  return {
    "company": companies[0] if companies else {"name": None, "org_number": None, "accounting_framework": None},
    "settings": stored[0] if stored else None,
    "period": periods[0],
    "accounts": accounts,
    "sequences": sequences,
    "cash_accounts": cash_accounts,
    "members": members,
    "api_keys": api_keys,
    "dimensions": [row["name"] for row in dimensions],
    "connections": connections,
    "collections": collections[0] if collections else None,
    "switched_rules": {"switches": _set_keys(switches), "vouchers": _set_keys(written)},
    "labels": await _labels(session, company_id, member_ids),
    "env": {
      "app_name": branding.app_name,
      "app_url": branding.app_url,
      "hosted": not is_self_hosted() and (_HOSTED_APP_URL_HINT in branding.app_url or mfa_required),
      "mfa_required": mfa_required,
      "app_version": app_version,
      "generated_at": re.sub(r"\+00:00$", "Z", (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="milliseconds")),
    },
  }


def _set_keys(flags: Mapping[str, bool]) -> set[str]:
  return {key for key, on in flags.items() if on}


async def _labels(session: AsyncSession, company_id: UUID | str, member_ids: Sequence[str]) -> dict[str, str]:
  if not member_ids:
    return {}
  try:
    async with session.begin_nested():
      return await resolve_user_labels_from_profiles(session, member_ids, company_id)
  except Exception as error:
    log.warning("user label resolution failed", companyId=str(company_id), error=str(error))
    return {}


async def generate_systemdokumentation(
  session: AsyncSession, company_id: UUID | str, period_id: str, *, app_version: str | None = None
) -> dict[str, Any] | None:
  """generateSystemdokumentation: None when the räkenskapsår is not the company's."""
  facts = await load_systemdokumentation_facts(session, company_id, period_id, app_version=app_version)
  return build_systemdokumentation(facts) if facts else None
