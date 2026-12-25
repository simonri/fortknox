"""What a failed BankID consent means to the person, in Swedish and English (port of src/lib/bank-feed/failure-text.ts).

The connector relays the provider's own code (failureCode, providerCode) and never prose; these texts are the Swedish
meanings Open Payments publishes for its response messages, with an English counterpart. The same table is published under
the `bankFeed` namespace of the web messages so the browser can localise a code itself (test_bank_feed_failure_text.py keeps
the two in step).

A code whose action is in the online bank (an agreement, a right, a BankID setting, KYC) is permanent for the flow: trying
again here cannot help, so the step shows the text and no Försök igen.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal

from api.common.zod import js_trim


@dataclass(frozen=True, slots=True)
class FailureText:
  sv: str
  en: str


_TEXTS: dict[str, FailureText] = {
  # Our code (bank_feed_connect.refusal_provider_code) for a refusal that names the X-AffiliatedASPSP-ID header: the bank
  # takes no request without one of its offices chosen. Chosen in the bank step, so the person starts again there.
  "AFFILIATED_ASPSP_ID_MISSING": FailureText(
    sv="Banken behöver veta vilket kontor kopplingen gäller. Stäng, börja om och välj kontoret i listan under banken.",
    en="The bank needs to know which office the connection is for. Close, start again and pick the office in the list under the bank.",
  ),
  "ACCESS_EXCEEDED": FailureText(
    sv="Åtkomsten till kontot har överskridit det tillåtna antalet per dag.",
    en="The account has been read more times today than the consent allows.",
  ),
  "ACCESS_EXPIRED": FailureText(
    sv="Åtkomsten till banken har gått ut. Koppla banken igen med BankID.",
    en="Access to the bank has expired. Connect the bank again with BankID.",
  ),
  "AUTHENTICATION_FAILED": FailureText(
    sv="Autentiseringen misslyckades. Försök igen.",
    en="Authentication failed. Try again.",
  ),
  "AUTHENTICATION_SESSION_EXPIRED": FailureText(
    sv="Autentiseringssessionen gick ut. Starta om och slutför BankID inom 30 sekunder.",
    en="The authentication session expired. Start again and finish BankID within 30 seconds.",
  ),
  "AUTHENTICATION_SESSION_ONGOING": FailureText(
    sv="En annan inloggningssession pågår redan. Vänta några minuter och försök igen.",
    en="Another login session is already in progress. Wait a few minutes and try again.",
  ),
  "AUTHENTICATION_SESSION_PSU_CANCELLED": FailureText(
    sv="Användaren avbröt autentiseringen.",
    en="The user cancelled the authentication.",
  ),
  "AUTHENTICATION_STATUS_FAILED": FailureText(
    sv="Misslyckades med att få autentiseringsstatus. Försök igen.",
    en="The authentication status could not be read. Try again.",
  ),
  "BANK_AGREEMENT_MISSING": FailureText(
    sv="Avtal med internetbanken saknas. Logga in i internetbanken och kontrollera kontoinställningarna.",
    en="The online bank agreement is missing. Log in to the online bank and check the account settings.",
  ),
  "BANK_INVALID_RESPONSE": FailureText(
    sv="Banken returnerade ett oväntat svar och begäran kunde inte slutföras.",
    en="The bank returned an unexpected response and the request could not be completed.",
  ),
  "BANK_REQUEST_LIMIT_EXCEEDED": FailureText(
    sv="För många förfrågningar till banken. Försök igen om en stund.",
    en="Too many requests to the bank. Try again in a moment.",
  ),
  "BANK_SERVICE_UNAVAILABLE": FailureText(
    sv="Problem med bankens API-tjänst. Försök igen om en stund.",
    en="The bank's API service has problems. Try again in a moment.",
  ),
  "BANKID_EXTENDED_USE_REQUIRED": FailureText(
    sv="Aktivera Mobilt BankID för utökad användning i internetbanken och försök igen.",
    en="Activate Mobile BankID for extended use in the online bank and try again.",
  ),
  "BANKID_NOT_ACTIVATED": FailureText(
    sv="BankID är inte aktiverat för banken. Logga in i internetbanken med Mobilt BankID först.",
    en="BankID is not activated for the bank. Log in to the online bank with Mobile BankID first.",
  ),
  "CONSENT_EXPIRED": FailureText(
    sv="Medgivandet har gått ut. Koppla banken igen med BankID.",
    en="The consent has expired. Connect the bank again with BankID.",
  ),
  "CONSENT_INVALID": FailureText(
    sv="Inget giltigt medgivande hittades. Koppla banken igen med BankID.",
    en="No valid consent was found. Connect the bank again with BankID.",
  ),
  "CONSENT_REVOKED": FailureText(
    sv="Medgivandet återkallades av användaren. Koppla banken igen med BankID.",
    en="The consent was revoked by the user. Connect the bank again with BankID.",
  ),
  "INTERNAL_SERVER_ERROR": FailureText(
    sv="Problem med API-tjänsten. Försök igen om en stund.",
    en="The API service has problems. Try again in a moment.",
  ),
  "KYC_INVALID": FailureText(
    sv="Banken behöver uppdaterad kundkännedom. Fyll i den i internetbanken och försök igen.",
    en="The bank needs updated customer due diligence. Complete it in the online bank and try again.",
  ),
  "PSU_ACCOUNT_MISSING": FailureText(
    sv="Banken hittade inga konton för företaget med den här inloggningen. Välj rätt bank eller bankkontor, "
    + "och kontrollera att du har tillgång till företagets konton.",
    en="The bank found no accounts for the company with this login. Pick the right bank or bank office, "
    + "and check that you have access to the company's accounts.",
  ),
  "PSU_ACCOUNT_MULTIPLE_AFFILIATED_BANKS": FailureText(
    sv="Användaren har konton i flera anslutna banker. Välj vilken sparbank kopplingen gäller.",
    en="The user has accounts at several affiliated banks. Pick which savings bank the connection is for.",
  ),
  # Connect's code for a refusal that names the PSU-Authoriser-ID header (the provider documents none): fixed here by
  # filling in the field, so not permanent.
  "PSU_AUTHORISER_ID_MISSING": FailureText(
    sv="Nordea Corporate Netbank behöver ert inloggnings-ID. Fyll i det och försök igen.",
    en="Nordea Corporate Netbank needs your logon ID. Fill it in and try again.",
  ),
  "PSU_CREDENTIALS_INVALID": FailureText(
    sv="Det valda avtalet överensstämmer inte med företagets organisationsnummer. Kontrollera uppgifterna.",
    en="The selected agreement does not match the company's organisation number. Check the details.",
  ),
  "PSU_OPEN_BANKING_RIGHTS_MISSING": FailureText(
    sv="Behörighet saknas för att utföra förfrågningar i Open Banking. Lägg till tredjepartstjänster (API/Open Banking) i internetbanken.",
    en="Not authorised to perform Open Banking requests. Add third-party services (API/Open Banking) in the online bank.",
  ),
  "PSU_RIGHTS_MISSING": FailureText(
    sv="Misslyckades på grund av ogiltig eller saknad användar- eller åtkomsträttighet. Ändra användarens rättigheter i internetbanken.",
    en="Failed because of an invalid or missing user or access right. Change the user's rights in the online bank.",
  ),
  "RESOURCE_UNKNOWN": FailureText(
    sv="Resursen hittades inte. Den är felaktig, borttagen eller har gått ut.",
    en="The resource was not found. It is incorrect, removed or expired.",
  ),
  "SCA_REDIRECT_UNSUPPORTED": FailureText(
    sv="Banken vill att du signerar på sin egen sida. Starta om och välj att signera på bankens sida.",
    en="The bank wants you to sign on its own page. Start again and choose to sign on the bank's page.",
  ),
  "SIGNING_SESSION_EXPIRED": FailureText(
    sv="Signeringssessionen gick ut. Starta om och signera inom 30 sekunder.",
    en="The signing session expired. Start again and sign within 30 seconds.",
  ),
  "SIGNING_SESSION_PSU_CANCELLED": FailureText(
    sv="Användaren avbröt signeringen.",
    en="The user cancelled the signing.",
  ),
  "SIGNING_UNSUCCESSFUL": FailureText(
    sv="Signeringen misslyckades. Försök igen.",
    en="The signing was unsuccessful. Try again.",
  ),
  "STRONGER_AUTHENTICATION_NEEDED": FailureText(
    sv="Starkare autentisering krävs.",
    en="Stronger authentication is needed.",
  ),
  "UNEXPECTED_ERROR": FailureText(
    sv="Okänt felmeddelande från banken. Försök igen.",
    en="Unknown error message from the bank. Try again.",
  ),
}
OPEN_BANKING_FAILURE_TEXTS: Mapping[str, FailureText] = MappingProxyType(_TEXTS)

OPEN_BANKING_PERMANENT_FAILURES: frozenset[str] = frozenset(
  {
    "BANK_AGREEMENT_MISSING",
    "BANKID_EXTENDED_USE_REQUIRED",
    "BANKID_NOT_ACTIVATED",
    "KYC_INVALID",
    "PSU_ACCOUNT_MISSING",
    "PSU_CREDENTIALS_INVALID",
    "PSU_OPEN_BANKING_RIGHTS_MISSING",
    "PSU_RIGHTS_MISSING",
  }
)
"""Codes the person resolves in the online bank, not by trying again here (the provider's Action column: "Login to online bank
and check bank account settings", "Add third party services (API/Open Banking) in online bank", "Edit user rights in online
bank", "Complete KYC in online banking", "activate Mobile BankID for extended use", "Check end user credentials", "Select
relevant bank office")."""

_CATCH_ALL = "UNEXPECTED_ERROR"
"""The provider's catch-all: a code with a sentence that names no cause ("Okänt felmeddelande från banken")."""

OPEN_BANKING_GENERIC_FAILURE = FailureText(
  sv="BankID-signeringen kunde inte slutföras. Försök igen.",
  en="The BankID signing could not be completed. Try again.",
)

_BANK_REFUSAL_CODES = frozenset({"BANK_PROVIDER_REFUSED", "BANK_PROVIDER_UNAVAILABLE"})
"""The error codes a bank's refusal is answered with, the bank's own code in details.provider_code."""


def _key(code: str | None) -> str:
  return js_trim(code or "").upper()


def is_permanent_consent_failure(code: str | None) -> bool:
  """Whether a provider failure code is one the person must act on in the online bank: no automatic retry offer."""
  return _key(code) in OPEN_BANKING_PERMANENT_FAILURES


def refusal_names_reason(code: str | None) -> bool:
  """Whether a refusal's provider code tells the person something to act on: a code with a sentence of its own here, the
  catch-all left out. A refusal without one ends in the generic line, so a flow that can still do something itself does that
  first (a restart creates the consent anew)."""
  key = _key(code)
  return key != _CATCH_ALL and key in OPEN_BANKING_FAILURE_TEXTS


def consent_failure_text(code: str | None) -> FailureText:
  """The person's sentence for a provider failure code; the generic one when the code is unknown or absent."""
  return OPEN_BANKING_FAILURE_TEXTS.get(_key(code), OPEN_BANKING_GENERIC_FAILURE)


def bank_refusal_message(code: Any, details: Any, locale: Literal["sv", "en"]) -> str | None:
  """The person's sentence for a bank's refusal as its error envelope carries it (code, details.provider_code), in the
  reader's language: the registry's English for these codes is the line for a refusal we have no sentence for. None for a
  provider code without a sentence of its own, and for every other error code."""
  if not isinstance(code, str) or code not in _BANK_REFUSAL_CODES:
    return None
  provider_code = details.get("provider_code") if isinstance(details, Mapping) else None
  text = OPEN_BANKING_FAILURE_TEXTS.get(_key(provider_code)) if isinstance(provider_code, str) else None
  if text is None:
    return None
  return text.en if locale == "en" else text.sv
