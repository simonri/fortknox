"""The errors of the collections and delivery ports, and the words they are shown with (port of src/lib/collections/errors.ts,
completed early by invoicing.api.16; its test rows stay with invoicing.api.18).

Every adapter (the Connect adapter and the fake) raises CollectionsError with a stable `code`: a contract code from the
service's envelope, one of the connector's adapter-side codes (api.mcp.service), or one of the ledger's own. `detail` is the
service's prose, for logs only.

The provider is never named in code: user-facing text says `{provider}`, which the caller fills from the catalogue's
displayName, then the name stored on the company's connection row, then the neutral word (PROVIDER_FALLBACK_NAME).
"""

from typing import Literal, Self

from api.common.zod import js_trim
from api.mcp.service import CONNECTOR_UNREACHABLE_CODE, ConnectorCallError

type CollectionsLocale = Literal["sv", "en"]

COLLECTIONS_NOT_FOUND = "COLLECTIONS_NOT_FOUND"
"""The fake adapter has no such case, delivery or settlement."""

COLLECTIONS_DISABLED = "COLLECTIONS_DISABLED"
"""Start work is switched off for this company (kill switch, pilot list, ladder or delivery flag)."""

COLLECTIONS_NOT_ACTIVE = "COLLECTIONS_NOT_ACTIVE"
"""Start work needs an active connection (and, for delivery and the batch, the company's opt-in)."""

COLLECTIONS_UNAVAILABLE = "COLLECTIONS_UNAVAILABLE"
"""The connection's route has no adapter on this installation (route 'connect' without a connector key)."""

COLLECTIONS_CONNECTION_NOT_FOUND = "COLLECTIONS_CONNECTION_NOT_FOUND"
"""The company has no live connection (none yet, or the last one has ended)."""

COLLECTIONS_APPLICATION_NOT_RECEIVED = "COLLECTIONS_APPLICATION_NOT_RECEIVED"
"""An application failed on the way and the provider still holds nothing of it: the form is handed back."""

COLLECTIONS_CONNECTION_EXISTS = "COLLECTIONS_CONNECTION_EXISTS"
"""A live connection exists already: one per company."""

COLLECTIONS_CONNECTION_STEP = "COLLECTIONS_CONNECTION_STEP"
"""The connection is not at the activation step the request is for."""

COLLECTIONS_DISCONNECT_BLOCKED = "COLLECTIONS_DISCONNECT_BLOCKED"
"""Open cases, unbooked collected payments or unbooked settlements keep the connection alive."""

COLLECTIONS_PROVIDER_UNAVAILABLE = "COLLECTIONS_PROVIDER_UNAVAILABLE"
"""The catalogue cannot be read, or does not offer the capability, so there are no terms to consent to."""

COLLECTIONS_TERMS_CHANGED = "COLLECTIONS_TERMS_CHANGED"
"""The terms the admin read are not the version the provider presents now."""

COLLECTIONS_PAYOUT_ACCOUNT_INVALID = "COLLECTIONS_PAYOUT_ACCOUNT_INVALID"
"""The payout account is not one of the company's bank accounts with the chosen kind of number."""

COLLECTIONS_ORG_NUMBER_MISSING = "COLLECTIONS_ORG_NUMBER_MISSING"
"""The company has no valid organisation number to apply with."""

CONNECTOR_PROTOCOL_ERROR = "CONNECTOR_PROTOCOL_ERROR"
"""Connect answered in a shape the contract does not know (connector-error.ts CONNECTOR_PROTOCOL_ERROR_CODE)."""


class CollectionsError(ConnectorCallError):
  @classmethod
  def from_connector(cls, error: ConnectorCallError) -> Self:
    """CollectionsError.from: the same failure as a collections one (the caller raises it `from` the original)."""
    if isinstance(error, cls):
      return error
    return cls(str(error), code=error.code, retryable=error.retryable, detail=error.detail, status=error.status)


PROVIDER_FALLBACK_NAME: dict[CollectionsLocale, str] = {"sv": "inkassobolaget", "en": "the collection agency"}


def provider_display_name(*, catalogue_name: str | None = None, connection_name: str | None = None, locale: CollectionsLocale = "sv") -> str:
  return js_trim(catalogue_name or "") or js_trim(connection_name or "") or PROVIDER_FALLBACK_NAME[locale]


_ENVELOPE_CODE_ALIASES = {
  CONNECTOR_UNREACHABLE_CODE: "COLLECTIONS_CONNECTOR_UNREACHABLE",
  CONNECTOR_PROTOCOL_ERROR: "COLLECTIONS_CONNECTOR_PROTOCOL_ERROR",
  "CONNECTOR_SCOPE_MISSING": "COLLECTIONS_CONNECTOR_SCOPE_MISSING",
  "CONNECTOR_RATE_LIMITED": "COLLECTIONS_CONNECTOR_RATE_LIMITED",
}
"""Codes the structured-error registry words for Peppol: a collections failure is answered under its own code instead."""

COLLECTIONS_ERROR_MESSAGES: dict[str, tuple[str, str]] = {
  "COLLECTIONS_DISABLED": (
    "Inkasso är inte tillgängligt just nu.",
    "Debt collection is not available right now.",
  ),
  "COLLECTIONS_NOT_ACTIVE": (
    "Aktivera inkasso och utskick först.",
    "Activate debt collection and delivery first.",
  ),
  "COLLECTIONS_UNAVAILABLE": (
    "Kopplingen till {provider} är inte konfigurerad i den här miljön.",
    "The connection to {provider} is not configured in this environment.",
  ),
  "COLLECTIONS_NOT_FOUND": (
    "Ärendet finns inte hos {provider}.",
    "{provider} has no such case.",
  ),
  "COLLECTIONS_CONNECTOR_UNREACHABLE": (
    "Kunde inte nå {provider} just nu. Försök igen om en stund.",
    "Could not reach {provider} right now. Try again shortly.",
  ),
  "COLLECTIONS_CONNECTOR_PROTOCOL_ERROR": (
    "Svaret från {provider} kunde inte tolkas. Kontakta support om felet kvarstår.",
    "The answer from {provider} could not be read. Contact support if the problem persists.",
  ),
  "COLLECTIONS_CONNECTOR_SCOPE_MISSING": (
    "Kopplingsnyckeln saknar behörighet för inkasso och utskick. Kontakta support.",
    "The connector key lacks permission for debt collection and delivery. Contact support.",
  ),
  "COLLECTIONS_CONNECTOR_RATE_LIMITED": (
    "För många anrop till {provider} på kort tid. Vänta en stund och försök igen.",
    "Too many calls to {provider} in a short time. Wait a moment and try again.",
  ),
  "COLLECTIONS_CONNECTOR_ERROR": (
    "{provider} svarade med ett fel. Försök igen om en stund.",
    "{provider} answered with an error. Try again shortly.",
  ),
  "COLLECTIONS_CONNECTION_NOT_FOUND": (
    "Företaget har ingen koppling för påminnelser och inkasso.",
    "The company has no connection for reminders and debt collection.",
  ),
  "COLLECTIONS_CONNECTION_EXISTS": (
    "Företaget har redan en koppling för påminnelser och inkasso.",
    "The company already has a connection for reminders and debt collection.",
  ),
  "COLLECTIONS_CONNECTION_STEP": (
    "Aktiveringen är inte i det steget längre. Ladda om sidan.",
    "The activation is no longer at that step. Reload the page.",
  ),
  "COLLECTIONS_DISCONNECT_BLOCKED": (
    "Kopplingen kan inte avslutas medan det finns öppna ärenden eller obokförda inbetalningar och avräkningar.",
    "The connection cannot be ended while there are open cases or unbooked payments and settlements.",
  ),
  "COLLECTIONS_PROVIDER_UNAVAILABLE": (
    "Villkoren för inkasso kunde inte hämtas just nu. Försök igen om en stund.",
    "The terms for debt collection could not be fetched right now. Try again shortly.",
  ),
  "COLLECTIONS_TERMS_CHANGED": (
    "{provider} har en nyare version av villkoren. Läs och godkänn den för att fortsätta.",
    "{provider} has a newer version of its terms. Read and accept it to continue.",
  ),
  "COLLECTIONS_PAYOUT_ACCOUNT_INVALID": (
    "Välj ett bankkonto med bankgiro, plusgiro eller kontonummer för utbetalningarna.",
    "Choose a bank account with a bankgiro, plusgiro or account number for the payouts.",
  ),
  "COLLECTIONS_ORG_NUMBER_MISSING": (
    "Lägg till företagets organisationsnummer under Företag först.",
    "Add the company's organisation number under Company first.",
  ),
  "COLLECTIONS_APPLICATION_NOT_RECEIVED": (
    "Ansökan gick inte igenom hos {provider}. Skicka den igen.",
    "The application did not go through at {provider}. Send it again.",
  ),
  "COLLECTION_NOT_ELIGIBLE": (
    "Fakturan uppfyller inte kraven för att skickas till inkasso.",
    "The invoice does not meet the requirements for debt collection.",
  ),
  "COLLECTION_REMAINING_CHANGED": (
    "Fakturans kvarvarande belopp har ändrats. Öppna dialogen igen.",
    "The invoice's remaining amount has changed. Open the dialog again.",
  ),
  "COLLECTION_BANK_CANDIDATES": (
    "Det finns inbetalningar som kan vara betalning av fakturan.",
    "There are incoming payments that may be payment of the invoice.",
  ),
  "COLLECTION_BANK_STALE": (
    "Banken har inte synkats det senaste dygnet.",
    "The bank has not been synced in the last 24 hours.",
  ),
  "COLLECTION_ATTESTATION_REQUIRED": (
    "Bekräfta kontrollerna i dialogen innan fakturan skickas.",
    "Confirm the checks in the dialog before the invoice is sent.",
  ),
  "COLLECTION_ATTESTATION_WEB_ONLY": (
    "Det här måste godkännas av en person i Fortknox.",
    "This must be approved by a person in Fortknox.",
  ),
  "COLLECTION_CASE_EXISTS": (
    "Fakturan har redan ett ärende.",
    "The invoice already has a case.",
  ),
  "COLLECTION_CASE_NOT_FOUND": (
    "Fakturan har inget öppet ärende hos {provider}.",
    "The invoice has no open case at {provider}.",
  ),
  "COLLECTION_ACTION_MESSAGE_REQUIRED": (
    "Skriv kort vad det gäller, minst tio tecken.",
    "Describe it briefly, at least ten characters.",
  ),
  "COLLECTION_START_STEP_UNAVAILABLE": (
    "{provider} kan inte börja med det steget.",
    "{provider} cannot start with that step.",
  ),
  "COLLECTION_REMINDER_FEE_NOT_AGREED": (
    "En påminnelse från {provider} kostar kunden en påminnelseavgift, och den får bara tas ut om den var avtalad när fakturan ställdes ut. "
    + "Börja med inkassokrav, eller ange i inkassoinställningarna från vilket datum avgiften står i dina villkor.",
    "A reminder from {provider} costs the customer a reminder fee, which may only be charged if it was agreed when the invoice was issued. "
    + "Start with a collection notice, or set in the collection settings the date your terms have included the fee.",
  ),
  "COLLECTION_PAYMENT_HISTORY_UNSUPPORTED": (
    "Fakturans betalningar kan inte rapporteras till {provider}. Kontrollera betalningarna på fakturan.",
    "The invoice's payments cannot be reported to {provider}. Check the payments on the invoice.",
  ),
  "COLLECTION_DOCUMENT_UNAVAILABLE": (
    "Fakturans PDF kunde inte tas fram. Försök igen om en stund.",
    "The invoice PDF could not be produced. Try again shortly.",
  ),
  "COLLECTION_DOCUMENT_TOO_LARGE": (
    "Fakturans PDF är för stor för att skickas till {provider}.",
    "The invoice PDF is too large to send to {provider}.",
  ),
  "COLLECTION_DOCUMENT_CHANGED": (
    "Den arkiverade PDF:en stämmer inte med den som skickades. Kontakta support.",
    "The archived PDF does not match the one that was sent. Contact support.",
  ),
  "COLLECTION_REGISTER_PAYMENT": (
    "Bokför betalningen på fakturan. Den rapporteras till {provider} och ärendet avslutas när hela beloppet är betalt.",
    "Record the payment on the invoice. It is reported to {provider} and the case closes when the whole amount is paid.",
  ),
  "COLLECTION_START_VIA_HANDOVER": (
    "Starta ärendet från fakturan med Skicka till inkasso, så att samma kontroller som vid en överlämning görs först.",
    "Start the case from the invoice with Send to debt collection, so the same checks as a handover run first.",
  ),
  "COLLECTION_WITHDRAW_FEE_UNACKNOWLEDGED": (
    "{provider} kan ta ut en avgift för återkallelsen enligt sina villkor. Bekräfta det innan ärendet återkallas.",
    "{provider} may charge a fee for the withdrawal under its terms. Confirm this before the case is withdrawn.",
  ),
  "COLLECTION_PAUSE_UNTIL_INVALID": (
    "Välj ett datum efter i dag och högst 14 dagar fram, eller pausa utan datum.",
    "Choose a date after today and at most 14 days ahead, or pause without a date.",
  ),
  "COLLECTION_PAYMENT_NOT_REPORTED": (
    "En betalning på fakturan är inte rapporterad till {provider} än. Försök igen när den är rapporterad.",
    "A payment on the invoice has not been reported to {provider} yet. Try again once it is reported.",
  ),
  "CONNECTOR_UPSTREAM_DISABLED": (
    "Tjänsten är tillfälligt avstängd.",
    "The service is temporarily switched off.",
  ),
  "CONNECTOR_IDEMPOTENCY_IN_FLIGHT": (
    "Förfrågan behandlas redan. Försök igen om en stund.",
    "The request is already being processed. Try again shortly.",
  ),
  "CONNECTOR_IDEMPOTENCY_MISMATCH": (
    "En tidigare förfrågan med samma nyckel innehöll andra uppgifter, så inget skickades. Kontakta support.",
    "An earlier request with the same key carried different data, so nothing was sent. Contact support.",
  ),
  "CONNECTOR_CONTRACT_VERSION_UNSUPPORTED": (
    "Den här versionen av Fortknox är för gammal för kopplingstjänsten. Uppdatera installationen.",
    "This version of Fortknox is too old for the connector service. Update the installation.",
  ),
  "CONNECTOR_CONNECTION_NOT_OWNED": (
    "Kopplingen till {provider} hör inte till det här företaget. Kontakta support.",
    "The connection to {provider} does not belong to this company. Contact support.",
  ),
  "CONNECTOR_COLLECTIONS_NOT_ONBOARDED": (
    "Företaget är inte anslutet till {provider} ännu.",
    "The company is not connected to {provider} yet.",
  ),
  "CONNECTOR_COLLECTIONS_NOT_APPROVED": (
    "{provider} har inte godkänt företaget ännu.",
    "{provider} has not approved the company yet.",
  ),
  "CONNECTOR_COLLECTIONS_CASE_NOT_OWNED": (
    "Ärendet hör inte till det här företaget hos {provider}.",
    "The case does not belong to this company at {provider}.",
  ),
  "CONNECTOR_COLLECTIONS_ACTION_UNAVAILABLE": (
    "Det går inte att göra det i ärendets nuvarande läge.",
    "That is not possible in the case's current state.",
  ),
  "CONNECTOR_COLLECTIONS_DEBTOR_INVALID": (
    "{provider} godtog inte kunduppgifterna. Kontrollera adress och person- eller organisationsnummer.",
    "{provider} did not accept the customer details. Check the address and the personal identity or organisation number.",
  ),
  "CONNECTOR_COLLECTIONS_DUPLICATE_CASE": (
    "{provider} har redan ett öppet ärende för fakturan.",
    "{provider} already has an open case for the invoice.",
  ),
  "CONNECTOR_COLLECTIONS_AMOUNT_INVALID": (
    "{provider} godtog inte beloppet.",
    "{provider} did not accept the amount.",
  ),
  "CONNECTOR_DELIVERY_METHOD_UNAVAILABLE": (
    "Utskickssättet är inte tillgängligt för den här kunden.",
    "The delivery method is not available for this customer.",
  ),
  "CONNECTOR_DELIVERY_DOCUMENT_REJECTED": (
    "{provider} godtog inte fakturans PDF.",
    "{provider} did not accept the invoice PDF.",
  ),
}
"""(Swedish, English) templates; `{provider}` is replaced by the provider's name."""


def collections_envelope_code(code: str) -> str:
  """The code a collections or delivery failure is answered under: COLLECTIONS_CONNECTOR_ERROR for one no message is written for
  (an HTTP status, an unknown upstream code)."""
  if code in _ENVELOPE_CODE_ALIASES:
    return _ENVELOPE_CODE_ALIASES[code]
  return code if code in COLLECTIONS_ERROR_MESSAGES else "COLLECTIONS_CONNECTOR_ERROR"


def collections_error_message(code: str, *, provider: str | None = None, locale: CollectionsLocale = "sv") -> str:
  """The sentence for a code with the provider's name filled in; the neutral word gets a capital at the start of a sentence."""
  template = COLLECTIONS_ERROR_MESSAGES[collections_envelope_code(code)][0 if locale == "sv" else 1]
  sentence = template.replace("{provider}", js_trim(provider or "") or PROVIDER_FALLBACK_NAME[locale])
  return sentence[:1].upper() + sentence[1:]
