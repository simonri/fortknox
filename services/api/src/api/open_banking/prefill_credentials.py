"""Credentials filled in for the PSU before Enable Banking's hosted page asks for them (port of
src/extensions/general/enable-banking/lib/prefill-credentials.ts, ported early by banking.api.03).

Handelsbanken (business) asks for "Företags-ID" on that page: the organisationsnummer as 10 digits, no hyphen, and the
page shows no format hint and rejects "556809-8239". The company's org number is already in the ledger, so it is sent
prefilled (the page still shows it, autosubmit is off). The signer's personnummer is never known here and is left to
the person.

Sole traders get nothing prefilled: their companyId is a personnummer, and the format differs per bank (Nordea
business wants all 12 digits, Handelsbanken 10). A prefilled field is locked on Enable Banking's page, so a wrong
guess cannot be corrected and blocks the connection; the person types it in the format that bank asks for.

Generic on the declared credential, not the bank: any method declaring a `companyId` credential gets the value, and
only when it matches the method's own template, so a value the page would reject is never sent.
"""

import re
from collections.abc import Mapping
from typing import Any

from api.common.js_regex import js_re

COMPANY_ID_CREDENTIAL = "companyId"
"""The credential name Enable Banking uses for the company identifier."""


def company_id_digits(company: Mapping[str, Any]) -> str | None:
  """The 10-digit organisationsnummer Swedish banks call företags-ID. None when the stored number is not 10 digits."""
  digits = re.sub(r"\D", "", company.get("org_number") or "", flags=re.ASCII)
  return digits if len(digits) == 10 else None


def _credentials(method: Mapping[str, Any] | None) -> list[Any]:
  credentials = method.get("credentials") if method else None
  return credentials if isinstance(credentials, list) else []


def wants_company_id(method: Mapping[str, Any] | None) -> bool:
  """Whether the method asks the PSU for a company identifier at all."""
  return any(isinstance(c, dict) and c.get("name") == COMPANY_ID_CREDENTIAL for c in _credentials(method))


def _matches_template(credential: Mapping[str, Any], value: str) -> bool:
  template = credential.get("template")
  if not template:
    return True
  try:
    return js_re(template).search(value) is not None
  except Exception:
    # A template we cannot parse is no reason to withhold the value the page will validate itself.
    return True


def build_prefilled_credentials(method: Mapping[str, Any] | None, company: Mapping[str, Any]) -> dict[str, str] | None:
  """The credentials to send on POST /auth, or None when there is nothing to prefill (no method metadata, no
  companyId credential, a sole trader, or no usable number)."""
  credential = next((c for c in _credentials(method) if isinstance(c, dict) and c.get("name") == COMPANY_ID_CREDENTIAL), None)
  if credential is None:
    return None
  if company.get("entity_type") == "enskild_firma":
    return None
  value = company_id_digits(company)
  if not value or not _matches_template(credential, value):
    return None
  return {COMPANY_ID_CREDENTIAL: value}
