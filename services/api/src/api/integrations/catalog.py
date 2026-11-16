# ruff: noqa: E501 (the manifests' prose, verbatim)
"""Which integrations a deployment enables, and their marketplace metadata.

Ports of Accounted's generated registry files (written by scripts/generate-extension-registry.ts from
extensions.config.json and each extension's manifest.json) and of the config's schema:

- src/extensions/extensions.schema.json: `KNOWN_EXTENSION_IDS`, the ids a config may name (its `enum`).
- src/lib/extensions/_generated/enabled-extensions.ts: `enabled_extension_ids()`. extensions.config.json becomes the
  FORTKNOX_INTEGRATIONS_ENABLED setting (comma-separated ids): unset is the config Accounted shipped
  (`ACCOUNTED_ENABLED_IDS`), empty enables none (Accounted's core-only build, `{"extensions": []}`). An id outside
  the schema's enum is refused, as the generator refused it.
- src/lib/extensions/_generated/sector-definitions.ts: `ACCOUNTED_DEFINITIONS`, the definition the generator writes
  for each schema id from its manifest.json (key order and optional keys as it wrote them: the shipped config's 16,
  then push-notifications and bolagsverket, which a config may enable), and `extension_definitions()`, the enabled
  ones by sector in config order. Product names in the prose say Fortknox where Accounted said Accounted or gnubok
  (PLAN 1, user-visible branding).
- src/lib/extensions/_generated/workspace-map.tsx (keys only, for get_extension_nav_items): `workspace_keys()`, the
  `sector/slug` of each enabled extension whose manifest names a workspace page. The components are the web app's.

Settings are read at call time, so a test (or the core-only CI run) can switch the set without reloading modules.
"""

from api.integrations.types import ExtensionDefinition
from api.settings import settings

KNOWN_EXTENSION_IDS: tuple[str, ...] = (
  "push-notifications",
  "invoice-inbox",
  "calendar",
  "enable-banking",
  "email",
  "arcim-migration",
  "tic",
  "mcp-server",
  "skatteverket",
  "cloud-backup",
  "document-extraction",
  "whatsapp-inbox",
  "woocommerce",
  "stripe",
  "shopify",
  "zettle",
  "mail",
  "bolagsverket",
)
"""extensions.schema.json's `extensions.items.enum`, in its order."""

ACCOUNTED_ENABLED_IDS: tuple[str, ...] = (
  "calendar",
  "enable-banking",
  "email",
  "arcim-migration",
  "tic",
  "mcp-server",
  "cloud-backup",
  "skatteverket",
  "invoice-inbox",
  "document-extraction",
  "stripe",
  "whatsapp-inbox",
  "woocommerce",
  "shopify",
  "zettle",
  "mail",
)
"""extensions.config.json as Accounted shipped it, in its order (the default when FORTKNOX_INTEGRATIONS_ENABLED is
unset)."""


class UnknownExtensionError(ValueError):
  def __init__(self, extension_id: str) -> None:
    super().__init__(f'Unknown extension ID "{extension_id}" in FORTKNOX_INTEGRATIONS_ENABLED. Available IDs: {", ".join(sorted(KNOWN_EXTENSION_IDS))}')
    self.extension_id = extension_id


def configured_extension_ids() -> tuple[str, ...]:
  """The enabled ids in config order, without duplicates (the schema's uniqueItems). Raises UnknownExtensionError
  for an id the schema does not list."""
  raw = settings.INTEGRATIONS_ENABLED
  if raw is None:
    return ACCOUNTED_ENABLED_IDS
  ids: list[str] = []
  for part in raw.split(","):
    extension_id = part.strip()
    if not extension_id:
      continue
    if extension_id not in KNOWN_EXTENSION_IDS:
      raise UnknownExtensionError(extension_id)
    if extension_id not in ids:
      ids.append(extension_id)
  return tuple(ids)


def enabled_extension_ids() -> frozenset[str]:
  """ENABLED_EXTENSION_IDS."""
  return frozenset(configured_extension_ids())


def is_extension_enabled(extension_id: str) -> bool:
  """`ENABLED_EXTENSION_IDS.has(id)`."""
  return extension_id in enabled_extension_ids()


def extension_definitions() -> dict[str, list[ExtensionDefinition]]:
  """EXTENSION_DEFINITIONS: the enabled extensions' definitions grouped by sector, in config order. A sector with no
  enabled extension has no key, as the generator wrote none."""
  by_slug = {d["slug"]: d for d in ACCOUNTED_DEFINITIONS}
  grouped: dict[str, list[ExtensionDefinition]] = {}
  for extension_id in configured_extension_ids():
    definition = by_slug.get(extension_id)
    if definition is not None:
      grouped.setdefault(definition["sector"], []).append(definition)
  return grouped


_WORKSPACE_KEYS_ALL: tuple[str, ...] = (
  "general/calendar",
  "general/enable-banking",
  "general/arcim-migration",
  "general/tic",
  "general/cloud-backup",
  "general/invoice-inbox",
  "general/push-notifications",
)


def workspace_keys() -> frozenset[str]:
  """The keys of WORKSPACES (workspace-map.tsx) for the enabled extensions."""
  enabled = enabled_extension_ids()
  return frozenset(key for key in _WORKSPACE_KEYS_ALL if key.split("/", 1)[1] in enabled)


ACCOUNTED_DEFINITIONS: tuple[ExtensionDefinition, ...] = (  # sector-definitions.ts entries, one per manifest
  {
    "slug": "calendar",
    "name": "Kalender",
    "sector": "general",
    "category": "operations",
    "icon": "Calendar",
    "dataPattern": "core",
    "description": "Fullständig kalendervy med månads-, vecko- och dagsvisning",
    "longDescription": "Se alla fakturadatum och deadlines i en interaktiv kalender med månads-, vecko- och dagsvy.",
    "readsCoreTables": ["invoices", "deadlines", "customers"],
  },
  {
    "slug": "enable-banking",
    "name": "Bankintegration (PSD2)",
    "sector": "general",
    "category": "import",
    "icon": "Landmark",
    "dataPattern": "manual",
    "description": "Automatisk banktransaktionssynk via PSD2",
    "longDescription": "Koppla ditt bankkonto direkt och synka transaktioner automatiskt via säker PSD2-bankintegration. Stöder de flesta svenska banker.",
    "hasOwnData": True,
    "subscriptionNotice": "Denna integration kräver ett aktivt Enable Banking-abonnemang. Utan abonnemang kommer bankintegration inte att fungera.",
  },
  {
    "slug": "email",
    "name": "E-post",
    "sector": "general",
    "category": "operations",
    "icon": "Mail",
    "dataPattern": "core",
    "description": "Skicka fakturor och påminnelser via e-post",
    "longDescription": "Aktiverar e-postfunktioner: skicka fakturor till kunder, automatiska betalningspåminnelser enligt valt schema, och e-postmeddelanden. Kräver ett Resend-konto med verifierad domän eller en egen SMTP-server (EMAIL_PROVIDER=smtp).",
    "readsCoreTables": ["invoices", "customers", "company_settings"],
  },
  {
    "slug": "arcim-migration",
    "name": "Systemmigration",
    "sector": "general",
    "category": "import",
    "icon": "ArrowRightLeft",
    "dataPattern": "manual",
    "description": "Migrera bokföring från Fortnox, Visma, Bokio, Björn Lundén eller Briox",
    "longDescription": "Flytta all bokföringsdata från ditt gamla system till Fortknox. Importerar kontoplan, verifikationer, kunder, leverantörer och öppna fakturor automatiskt via säker API-integration direkt med leverantören.",
  },
  {
    "slug": "tic",
    "name": "Bolagsuppgifter",
    "sector": "general",
    "category": "import",
    "icon": "Briefcase",
    "dataPattern": "manual",
    "description": "Hämta företagsinformation automatiskt vid registrering",
    "longDescription": "Fyll i företagsuppgifter automatiskt genom att ange organisationsnummer. Hämtar adress, momsregistrering, F-skattestatus och bankuppgifter från offentliga register via TIC.",
    "hasOwnData": True,
    "quickAction": {
      "label": "Företagsprofil",
      "description": "Visa offentliga uppgifter",
      "icon": "Briefcase",
      "href": "/e/general/tic",
      "order": 10,
    },
  },
  {
    "slug": "mcp-server",
    "name": "MCP-server (API)",
    "sector": "general",
    "category": "operations",
    "icon": "Terminal",
    "dataPattern": "manual",
    "description": "Gör bokföring via Claude, Cursor eller annan MCP-klient",
    "longDescription": "Exponerar Fortknox bokföringsmotor som MCP-verktyg (Model Context Protocol). Koppla din MCP-klient med en API-nyckel och gör bokföring genom konversation: visa okategoriserade transaktioner, bokför dem, skapa fakturor.",
  },
  {
    "slug": "cloud-backup",
    "name": "Molnsynkronisering",
    "sector": "general",
    "category": "operations",
    "icon": "Cloud",
    "dataPattern": "manual",
    "description": "Synka säkerhetsbackup till din egen molnlagring",
    "longDescription": "Koppla ditt Google Drive- eller Dropbox-konto och ladda upp en fullständig säkerhetsbackup med ett klick. Fortknox skapar en ZIP med SIE-filer, kvitton och behandlingshistorik och laddar upp till en egen mapp i din molnlagring. Du kan koppla båda samtidigt, med separata scheman. Perfekt för att uppfylla egna krav på redundans.",
    "hasOwnData": True,
    "subscriptionNotice": "Kräver ett Google- eller Dropbox-konto. Uppladdningar sker direkt till din egen molnlagring: ingen data lagras hos tredje part utöver den tjänst du väljer.",
  },
  {
    "slug": "skatteverket",
    "name": "Skatteverket Integration",
    "sector": "general",
    "category": "operations",
    "icon": "FileCheck",
    "dataPattern": "core",
    "description": "Skicka momsdeklaration direkt till Skatteverket via BankID.",
    "longDescription": "Anslut till Skatteverket med BankID och skicka din momsdeklaration direkt från Fortknox. Spara utkast, validera, lås och signera: utan att lämna appen.",
  },
  {
    "slug": "invoice-inbox",
    "name": "Dokumentinkorg",
    "sector": "general",
    "category": "import",
    "icon": "Inbox",
    "dataPattern": "both",
    "description": "Vidarebefordra leverantörsfakturor till en unik adress: dokumenten landar här med extraherade fält",
    "longDescription": "Varje bolag får en unik fakturainkorg-adress. Fakturor som skickas dit fångas automatiskt och fält som org.nr, OCR, bankgiro, belopp och förfallodatum läses av med AI. Kräver AI-funktionen i din prenumeration.",
    "readsCoreTables": ["document_attachments", "suppliers"],
    "hasOwnData": True,
  },
  {
    "slug": "document-extraction",
    "name": "AI-extrahering av underlag",
    "sector": "general",
    "category": "accounting",
    "icon": "MessageCircle",
    "dataPattern": "both",
    "description": "Läser kvitton och fakturor med AI och fyller i leverantör, belopp, moms och datum automatiskt",
    "longDescription": "Lyssnar på document.uploaded-händelser och kör Claude på varje uppladdat kvitto eller faktura (PDF eller bild), via AWS Bedrock eller Anthropics API beroende på vilka nycklar som är satta. De extraherade fälten skrivs till document_attachments.extracted_data så att den specialiserade bokföringsassistenten kan föreslå rätt BAS-konto utan att fråga användaren om sådant som redan står på underlaget. Hoppar över dokument som redan extraherats av andra extensions (t.ex. invoice-inbox) för att undvika dubbla AI-anrop.",
    "readsCoreTables": ["document_attachments", "invoice_inbox_items"],
  },
  {
    "slug": "stripe",
    "name": "Stripe-betalningar",
    "sector": "general",
    "category": "operations",
    "icon": "CreditCard",
    "dataPattern": "manual",
    "description": "Betalningslänkar på fakturor och automatisk avprickning via Stripe",
    "longDescription": "Koppla företagets Stripe-konto så skapas en betalningslänk automatiskt när du skickar en faktura. Betalningar prickas av mot rätt faktura och Stripe-utbetalningar bokförs med avgifter och moms.",
    "hasOwnData": True,
    "subscriptionNotice": "Denna integration kräver ett eget Stripe-konto. Stripes transaktionsavgifter tillkommer enligt ditt avtal med Stripe.",
  },
  {
    "slug": "whatsapp-inbox",
    "name": "WhatsApp-inkorg",
    "sector": "general",
    "category": "import",
    "icon": "MessageCircle",
    "dataPattern": "both",
    "description": "Skicka kvitton som foto eller PDF till Fortknox WhatsApp-nummer: de landar i Underlag med avlästa fält",
    "longDescription": "Koppla ditt mobilnummer med en engångskod och skicka sedan kvitton direkt i WhatsApp. Varje kvitto laddas upp till dokumentarkivet, fält som belopp och datum läses av med AI, och du får en bekräftelse i chatten. Bokföringen sker som vanligt i appen.",
    "readsCoreTables": ["company_members", "document_attachments", "invoice_inbox_items"],
    "hasOwnData": True,
  },
  {
    "slug": "woocommerce",
    "name": "WooCommerce",
    "sector": "general",
    "category": "import",
    "icon": "ShoppingCart",
    "dataPattern": "manual",
    "description": "Hämta betalda ordrar och återbetalningar från din WooCommerce-butik till transaktionsinkorgen",
    "longDescription": "Anslut din WooCommerce-butik så hämtas betalda ordrar och återbetalningar automatiskt varje natt till transaktionsinkorgen, som ett bankflöde för butiken. Inget bokförs automatiskt: du bokför raderna själv precis som vanliga banktransaktioner.",
    "hasOwnData": True,
  },
  {
    "slug": "shopify",
    "name": "Shopify",
    "sector": "general",
    "category": "import",
    "icon": "ShoppingBag",
    "dataPattern": "manual",
    "description": "Hämta betalda ordrar och återbetalningar från din Shopify-butik till Ordersidan",
    "longDescription": "Anslut din Shopify-butik så hämtas betalda ordrar och återbetalningar automatiskt varje natt till Ordersidan, med belopp, betalsätt och moms per sats. Inget bokförs automatiskt: du bokför varje order själv från Ordersidan.",
    "hasOwnData": True,
  },
  {
    "slug": "zettle",
    "name": "Zettle",
    "sector": "general",
    "category": "import",
    "icon": "CreditCard",
    "dataPattern": "manual",
    "description": "Hämta betalda köp och återbetalningar från Zettle till Ordersidan",
    "longDescription": "Anslut ditt Zettle-konto så hämtas betalda köp och återbetalningar automatiskt varje natt till Ordersidan, med belopp, betalsätt, moms per sats och radunderlag. Inget bokförs automatiskt: du bokför varje köp själv från Ordersidan.",
    "hasOwnData": True,
  },
  {
    "slug": "mail",
    "name": "Brevlådor",
    "sector": "general",
    "category": "operations",
    "icon": "Mail",
    "dataPattern": "manual",
    "description": "Låt Kvittojakten leta upp kvitton i era brevlådor",
    "longDescription": "Koppla en eller flera brevlådor, så letar Kvittojakten själv upp kvitton till kortköp som saknar underlag. Åtkomsten är läsbehörighet: agenten kan aldrig skicka, ändra eller radera något i din mejl. Inkorgen kopieras aldrig, utan bara mejl som kan vara ett kvitto till ett visst köp hämtas i stunden och släpps igen. Det som blir underlag arkiveras i ert vanliga sjuåriga arkiv, efter att du godkänt det.",
    "hasOwnData": True,
    "subscriptionNotice": "Kräver ett Google-konto. Varje brevlåda kopplas av sin egen ägare och kan kopplas från när som helst.",
  },
  {
    "slug": "push-notifications",
    "name": "Push-notiser",
    "sector": "general",
    "category": "operations",
    "icon": "Bell",
    "dataPattern": "core",
    "description": "Händelsenotiser för bokföringsaktiviteter",
    "longDescription": "Få push-notiser direkt i webbläsaren när viktiga händelser sker: nya fakturor, förfallna betalningar, slutförda bokföringar med mera.",
    "readsCoreTables": ["journal_entries", "invoices", "receipts"],
  },
  {
    "slug": "bolagsverket",
    "name": "Bolagsverket: digital årsredovisning",
    "sector": "general",
    "category": "operations",
    "icon": "Landmark",
    "dataPattern": "core",
    "description": "Lämna in årsredovisningen digitalt till Bolagsverket (iXBRL).",
    "longDescription": "Ladda upp årsredovisningen som iXBRL till Bolagsverkets eget utrymme, låt undertecknaren signera fastställelseintyget med e-legitimation hos Bolagsverket, och följ ärendet i appen via händelseaviseringar. Kräver avtal med Bolagsverket och organisationscertifikat för acceptans- och produktionsmiljön; testmiljön kan användas utan certifikat. Certifikatet läses enbart från miljövariablerna BOLAGSVERKET_CLIENT_CERT/BOLAGSVERKET_CLIENT_KEY (aldrig från inställningar), och BOLAGSVERKET_ENV sätter taket (test < accept < prod) för vilken miljö ett företag kan välja i inställningarna: utan miljövariabeln gäller endast testmiljön.",
  },
)
