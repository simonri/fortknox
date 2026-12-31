"""Org number and name lookups in TIC's register (port of src/extensions/general/tic/lib/lookup.ts), for the /lookup and /search routes,
the MCP lookup tool and the v1 API.

The results are the wire's: CompanyLookupResult, CompanySearchHit and RegistryLookupOutcome of company_lookup/types.py. One Lens call
per lookup; the client's cache absorbs retries."""

import math
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from api.common.invariants.org_number import normalize_org_number, registration_number_key
from api.common.js_json import js_number
from api.company_lookup.tic import tic_client
from api.company_lookup.tic.lens_status import is_lens_document_ceased
from api.company_lookup.tic.tic_types import TICAPIError, TICCompanyDocument, TICCompanyName, TICFinancialSummary
from api.company_lookup.tic_budget.budget import to_tic_call_purpose
from api.company_lookup.types import (
  CompanyLookupResult,
  CompanySearchHit,
  LookupBankAccount,
  LookupFiscalYear,
  LookupSniCode,
  RegistryAddress,
  RegistryLookupOutcome,
  RegistryUnavailableReason,
)

# The most hits the onboarding chip row shows for a name search.
COMPANY_SEARCH_LIMIT: Final = 5

_NON_DIGIT = re.compile(r"[^0-9]")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_UNAVAILABLE_REASONS: Final[dict[str, RegistryUnavailableReason]] = {
  "NOT_CONFIGURED": "not_configured",
  "RATE_LIMIT_EXCEEDED": "rate_limited",
  "TIMEOUT": "timeout",
}


def derive_fiscal_year_month_day(fin: TICFinancialSummary | None) -> LookupFiscalYear | None:
  """The fiscal year's MM-DD pair from the last financial summary (Unix seconds). None for a company that has never closed a period: its
  first year is derived from the registration date instead."""
  if not fin or not fin.get("periodStart") or not fin.get("periodEnd"):
    return None

  def to_month_day(unix_seconds: float) -> str | None:
    try:
      return (_EPOCH + timedelta(seconds=unix_seconds)).strftime("%m-%d")
    except (OverflowError, ValueError):
      return None

  start, end = to_month_day(fin["periodStart"]), to_month_day(fin["periodEnd"])
  return {"startMonthDay": start, "endMonthDay": end} if start or end else None


def registration_date_to_ms(unix_seconds: Any) -> int | float | None:
  """Lens dates are Unix seconds; the app-facing contract is a millisecond epoch, which its readers feed to `new Date()`."""
  if not isinstance(unix_seconds, int | float) or not math.isfinite(unix_seconds):
    return None
  return unix_seconds * 1000


def pick_company_name(names: Sequence[TICCompanyName]) -> str:
  """The registered legal name (firma). Lens types each name `legalName` or `particularName` (a särskilt företagsnamn, registered next to the
  firma for a branch or brand) and lists the newest first, so the first entry is wrong exactly when it matters. The v1 index called the firma
  `name`."""

  def first(*types: str) -> TICCompanyName | None:
    return next((n for n in names if n.get("companyNamingType") in types), None)

  entry = first("legalName") or first("name") or next((n for n in names if n.get("companyNamingType") != "particularName"), None) or next(iter(names), None)
  return (entry or {}).get("nameOrIdentifier") or ""


def lens_address(doc: TICCompanyDocument) -> RegistryAddress | None:
  address = doc.get("mostRecentRegisteredAddress")
  if not address:
    return None
  return {"street": address.get("streetAddress"), "postalCode": address.get("postalCode"), "city": address.get("city")}


def lens_bankgiros(doc: TICCompanyDocument) -> list[LookupBankAccount]:
  def written(number: Any) -> str:
    return js_number(number) if isinstance(number, int | float) else str(number)

  return [
    {"type": "bankgiro", "accountNumber": written(account["accountNumber"]), "bic": None}
    for account in doc.get("bankAccounts") or []
    if account.get("accountNumber") is not None and account.get("bankAccountType") == "bankgiro"
  ]


def lens_sni_codes(doc: TICCompanyDocument) -> list[LookupSniCode]:
  return [{"code": s["sni_2007Code"], "name": s.get("sni_2007Name") or ""} for s in doc.get("sniCodes") or [] if s.get("sni_2007Code")]


def lens_email(doc: TICCompanyDocument) -> str | None:
  addresses = doc.get("emailAddresses")
  return addresses[0].get("emailAddress") if addresses else None


def lens_phone(doc: TICCompanyDocument) -> str | None:
  numbers = doc.get("phoneNumbers")
  if not numbers:
    return None
  formatted = numbers[0].get("phoneNumberFormatted")
  return formatted if formatted is not None else numbers[0].get("e164PhoneNumber")


def map_document_to_lookup_result(doc: TICCompanyDocument) -> CompanyLookupResult:
  return {
    "companyName": pick_company_name(doc["names"]),
    "isCeased": is_lens_document_ceased(doc),
    "address": lens_address(doc),
    "registration": {"fTax": doc.get("isRegisteredForFTax") or False, "vat": doc.get("isRegisteredForVAT") or False},
    "bankAccounts": lens_bankgiros(doc),
    "email": lens_email(doc),
    "phone": lens_phone(doc),
    "sniCodes": lens_sni_codes(doc),
    "fiscalYear": derive_fiscal_year_month_day(doc.get("mostRecentFinancialSummary")),
    "legalEntityType": doc.get("legalEntityType"),
    "registrationDate": registration_date_to_ms(doc.get("registrationDate")),
  }


async def lookup_company_by_org_number(org_number: str, *, purpose: str | None = None, subject: str | None = None) -> CompanyLookupResult | None:
  """The company as a CompanyLookupResult, or None when no company has the number. Raises TICAPIError."""
  doc = await tic_client.search_company_by_org_number(org_number, purpose=purpose, subject=subject)
  return map_document_to_lookup_result(doc) if doc else None


async def lookup_company_outcome(org_number: str, charge: dict[str, Any] | None = None) -> RegistryLookupOutcome:
  """The lookup as core asks for it (LOOKUP_COMPANY_SERVICE): the register's own failures, a spent budget among them, are an `unavailable`
  answer with the reason, never a raise. The charge comes from core untyped, so it is read here."""
  charge = charge or {}
  subject = charge.get("subject")
  try:
    result = await lookup_company_by_org_number(
      org_number, purpose=to_tic_call_purpose(charge.get("purpose")), subject=subject if isinstance(subject, str) else None
    )
  except TICAPIError as error:
    return {"status": "unavailable", "reason": _UNAVAILABLE_REASONS.get(error.code or "", "registry_error")}
  return {"status": "found", "result": result} if result else {"status": "not_found"}


async def search_companies_for_lookup(query: str, *, purpose: str | None = None, subject: str | None = None) -> list[CompanySearchHit]:
  """Free-text name search: up to five CompanySearchHits, active companies first. Raises TICAPIError."""
  docs = await tic_client.search_companies_by_name(query, COMPANY_SEARCH_LIMIT, purpose=purpose, subject=subject)
  hits: list[CompanySearchHit] = [
    {"orgNumber": org_number, "result": map_document_to_lookup_result(doc)}
    for doc in docs
    if (org_number := lens_registration_to_org_number(doc["registrationNumber"]))
  ]
  # Stable: ceased companies sink below active ones but keep their rank.
  return sorted(hits, key=lambda hit: hit["result"]["isCeased"])


def lens_registration_to_org_number(registration_number: str) -> str | None:
  """Lens's number (10 digits, 16-prefixed 12, or a sole trader's 16) as the 10-digit org number, or None when it cannot become a valid one:
  creating a company would refuse it, so such a hit is dropped rather than dead-ending the journey at submit."""
  key = registration_number_key(_NON_DIGIT.sub("", registration_number))
  return key if key and normalize_org_number(key) else None
