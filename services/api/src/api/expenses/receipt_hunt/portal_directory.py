"""Where a supplier keeps its invoices, when it does not send them (port of src/lib/receipt-hunt/portal-directory.ts,
ported early by purchasing.api.02 for GET /extensions/ext/invoice-inbox/purchases).

Seeing "OPENAI  CHATGPT SUBSCR" on a statement is enough to say which page the invoice is on. The lookup happens at
read time and nothing is stored against a transaction, so adding an entry fixes every ledger at once. Only vendors
whose invoice a human fetches from a stable page belong here, never tax, salary or bank fees; each URL is the
shallowest one that certainly resolves (see the TS for the history of the entries).
"""

from dataclasses import dataclass

from api.documents.core_receipt_matcher import normalize_for_match
from api.expenses.receipt_hunt.select import can_have_email_receipt


@dataclass(frozen=True, slots=True)
class PortalEntry:
  vendor: str
  """How the vendor calls itself, for the interface to show."""
  aliases: tuple[str, ...]
  """Fragments of a bank descriptor, already folded the way the matcher folds them."""
  url: str
  """The page a person lands on to fetch the invoice."""
  note: str | None = None
  """What they will find there, when it is not obvious."""


PORTAL_DIRECTORY: tuple[PortalEntry, ...] = (
  PortalEntry(
    "Google Workspace", ("google workspace", "google gsuite", "google apps"), "https://admin.google.com", "Fakturor ligger under Fakturering i adminkonsolen."
  ),
  PortalEntry("OpenAI", ("openai", "chatgpt"), "https://platform.openai.com/settings/organization/billing", "Fakturor under Settings, Billing."),
  PortalEntry("Microsoft 365", ("microsoft", "msft", "office 365"), "https://admin.microsoft.com/#/billing/bills-payments/invoices"),
  PortalEntry("Microsoft Azure", ("azure",), "https://portal.azure.com", "Kostnadshantering och fakturering."),
  PortalEntry("Amazon Web Services", ("amazon web", "aws emea", "aws europe"), "https://console.aws.amazon.com/billing/home#/bills"),
  PortalEntry("Adobe", ("adobe",), "https://account.adobe.com/plans"),
  PortalEntry("Meta Ads", ("meta platforms", "facebook ads", "facebk"), "https://business.facebook.com/billing_hub/accounts"),
  PortalEntry("LinkedIn Ads", ("linkedin",), "https://www.linkedin.com/campaignmanager/accounts", "Fakturor under Billing center i Campaign Manager."),
  PortalEntry("Atlassian", ("atlassian", "jira", "confluence"), "https://admin.atlassian.com/billing"),
  PortalEntry("Hetzner", ("hetzner",), "https://accounts.hetzner.com/invoice"),
  PortalEntry("GitHub", ("github",), "https://github.com/settings/billing/summary"),
  PortalEntry("Cursor", ("cursor ai", "cursor com"), "https://cursor.com/settings"),
  PortalEntry("Loopia", ("loopia",), "https://customerzone.loopia.se"),
  # The vendors most often without underlag, each checked against the vendor's own help pages for whether the invoice is
  # mailed.
  PortalEntry("Google Ads", ("google ads",), "https://ads.google.com/aw/billing/documents", "Månadsutdrag och fakturor ligger under Fakturering, Dokument."),
  # "amazon web" (AWS) is longer and wins over "amazon".
  PortalEntry(
    "Amazon",
    ("amazon", "amzn", "prime membership"),
    "https://www.amazon.se/gp/css/order-history",
    "Fakturan hämtas per beställning under Dina beställningar. Kvitton för Prime finns under Mitt Amazon Prime.",
  ),
  PortalEntry("Cloudflare", ("cloudflare",), "https://dash.cloudflare.com/?to=/:account/billing", "Fakturorna ligger under Billing, Invoices and documents."),
  PortalEntry(
    "Hallon",
    ("hallon",),
    "https://www.hallon.se/mina-sidor",
    "Fakturasammanfattning och specifikation under Betalningar. Mina sidor visar sex månader bakåt.",
  ),
  # Telecoms: the portal holds every invoice whichever way it is delivered. Tre's company name on bank rows; "tre" alone
  # would match half the mailbox.
  PortalEntry("Tre", ("hi3g",), "https://www.tre.se/mitt3", "De 18 senaste fakturorna finns som PDF under Faktura i Mitt3."),
  PortalEntry("Telenor", ("telenor",), "https://mittforetag.telenor.se/", "Fakturorna ligger under Faktura, Fakturaöversikt i Mitt Företag."),
  PortalEntry("Telia", ("telia",), "https://mybusiness.telia.se/foretag/mybusiness", "Fakturorna ligger under Fakturor i MyBusiness."),
  PortalEntry(
    "Tele2",
    ("tele2",),
    "https://www.tele2.se/logga-in/smaforetag",
    "Fakturorna ligger under Fakturor i Mitt Tele2 Företag. Bara administratörer ser dem.",
  ),
)


def lookup_portal(descriptor: str | None) -> PortalEntry | None:
  """Which supplier a bank descriptor refers to, when we know where its invoices live. The descriptor is folded first;
  longer aliases win ("amazon web" over "amazon"). Salary and tax answer None: they have no invoice."""
  if not descriptor:
    return None
  if not can_have_email_receipt(descriptor):
    return None
  folded = normalize_for_match(descriptor)
  if not folded:
    return None
  best: PortalEntry | None = None
  best_length = 0
  for entry in PORTAL_DIRECTORY:
    for alias in entry.aliases:
      if len(alias) > best_length and alias in folded:
        best = entry
        best_length = len(alias)
  return best
