"""Whose accounts, at which bank, and who is present: the AisParty every Connect AIS call carries (port of
src/lib/bank-feed/party.ts). Forwarded to the provider as PSU headers, never stored by the service.

  - orgNumber: the company's organisationsnummer, 10 digits (api.companies.org_number): an enskild firma's is the owner's
    personnummer without its century.
  - accountContext: 'corporate' for every company but an enskild firma, whose bank agreement is the owner's private one
    ('private'). The context chosen at connect time is kept on bank_connections.psu_type ('business' | 'personal') so
    every later read uses the same one.
  - personalNumber: the PSU-ID the provider wants on every request. A call to a connection's existing consent sends the
    number the consent was created with (bank_connection_psus, api.auth.resource_psu): several banks require that same
    PSU-ID on every later call to it. Otherwise, and when none is stored or it cannot be read, the number the person
    typed, else for an enskild firma's private account its owner's personnummer (the organisationsnummer), else the one on
    file for the user the call acts for (api.auth.bankid_signer); the connection's owner on an unattended read. A
    co-signer's own authorisation on a partly signed consent carries the co-signer's number, never the stored one. None
    only when nothing is known.
  - psuIpAddress / psuUserAgent: set when a person asked (the bank does not count the read against the consent's
    unattended budget); None on the cron.
  - affiliatedAspspId: the sparbank behind a shared BIC, when the connection has one.
  - psuAuthoriserId: the logon id the person typed for Nordea Corporate Netbank (api.transactions.bank_feed_psu_authoriser),
    for a Nordea consent only; Connect puts it on the authorisation calls alone. Never stored.

The signer is order_request_signer.signer_from_request's dict {personalNumber, ipAddress, userAgent, psuAuthoriserId?},
with `lookupOnFile` False on the signatory link: the context's user is the sender there, and their number must never name
the firmatecknare's BankID, so without a typed number the party carries none.
"""

from collections.abc import Mapping
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.bankid_signer import normalize_signer_personal_number, signer_personal_number_on_file
from api.auth.resource_psu import ConnectionPsuSource, stored_connection_psu
from api.companies.entity_type import is_entity_type, uses_personnummer_as_org_number
from api.companies.org_number import company_org_number
from api.transactions.bank_feed_psu_authoriser import psu_authoriser_id_for

type PsuType = Literal["business", "personal"]
type AccountContext = Literal["corporate", "private"]

UNATTENDED_SIGNER: dict[str, str | None] = {"personalNumber": None, "ipAddress": None, "userAgent": None}
"""No person present: the cron and the balance refresh after an unattended read."""


def account_context_of(psu_type: str | None) -> AccountContext:
  return "private" if psu_type == "personal" else "corporate"


def psu_type_of(account_context: AccountContext) -> PsuType:
  return "personal" if account_context == "private" else "business"


async def _private_account_holder(session: AsyncSession, company_id: UUID | str, org_number: str, account_context: AccountContext) -> str | None:
  """The holder of a private-account consent when the company's organisationsnummer is its owner's personnummer (an
  enskild firma): that personnummer, 12 digits. The bank waits for the holder's BankID, and the person starting the
  connection may be someone else (a consultant at a byrå), whose own number would name the wrong BankID (crm#1298). None
  for a corporate agreement and every other form."""
  if account_context != "private":
    return None
  try:
    async with session.begin_nested():
      entity_type = (
        await session.execute(text("SELECT entity_type FROM companies WHERE id = CAST(:id AS uuid)"), {"id": str(company_id)})
      ).scalar_one_or_none()
  except DBAPIError:
    return None
  if not is_entity_type(entity_type) or not uses_personnummer_as_org_number(entity_type):
    return None
  return normalize_signer_personal_number(org_number)


def _refused(code: str, details: dict[str, str] | None = None) -> dict[str, Any]:
  return {"ok": False, "outcome": {"ok": False, "code": code, **({"details": details} if details else {})}}


async def build_bank_feed_party(session: AsyncSession, input_: Mapping[str, Any]) -> dict[str, Any]:
  """buildBankFeedParty. `input_`: {companyId, bic, affiliatedAspspId, psuType, signer, userId?, requireSigner?,
  connectionId?, coSigner?}. `userId`: whose number on file stands in when none was typed. `requireSigner`: a BankID start
  cannot do without a number, so refuse instead of sending nothing. `connectionId`: the connection whose existing consent
  the call reaches. `coSigner`: the second firmatecknare's own authorisation on a partly signed consent.

  Answers {ok: True, party, source}, `source` being where the number came from (what a new consent created with it stores,
  None when the party carries none), or {ok: False, outcome: {ok: False, code, details?}}."""
  signer: Mapping[str, Any] = input_["signer"]
  connection_id, co_signer, user_id = input_.get("connectionId"), bool(input_.get("coSigner")), input_.get("userId")
  on_link = signer.get("lookupOnFile") is False

  org_number = await company_org_number(session, input_["companyId"])
  if not org_number:
    return _refused("BANK_CONSENT_ORG_NUMBER_MISSING", {"field": "org_number", "reason": "missing"})
  typed = normalize_signer_personal_number(signer.get("personalNumber"))
  if signer.get("personalNumber") and not typed:
    return _refused("BANK_CONSENT_PERSONAL_NUMBER_REQUIRED", {"reason": "invalid"})

  account_context = account_context_of(input_.get("psuType"))
  stored = await stored_connection_psu(session, connection_id) if connection_id and not co_signer else None
  source: ConnectionPsuSource | None
  if stored:
    personal_number, source = stored.personal_number, stored.source
  elif typed:
    personal_number, source = typed, "signatory_link" if on_link else "typed"
  else:
    number = None if co_signer else await _private_account_holder(session, input_["companyId"], org_number, account_context)
    if not number and user_id and not on_link:
      number = await signer_personal_number_on_file(session, user_id)
    personal_number, source = number, "on_file" if number else None
  if input_.get("requireSigner") and not personal_number:
    return _refused("BANK_CONSENT_PERSONAL_NUMBER_REQUIRED")

  authoriser = psu_authoriser_id_for(input_["bic"], signer.get("psuAuthoriserId"))
  if not authoriser["ok"]:
    return _refused("VALIDATION_ERROR", {"field": "psu_authoriser_id", "reason": "invalid"})
  user_agent = signer.get("userAgent")
  return {
    "ok": True,
    "source": source,
    "party": {
      "orgNumber": org_number,
      "accountContext": account_context,
      "bic": input_["bic"],
      "personalNumber": personal_number,
      "psuIpAddress": signer.get("ipAddress"),
      "psuUserAgent": user_agent[:300] if user_agent else None,
      "affiliatedAspspId": input_.get("affiliatedAspspId"),
      **({"psuAuthoriserId": authoriser["value"]} if authoriser["value"] else {}),
    },
  }
