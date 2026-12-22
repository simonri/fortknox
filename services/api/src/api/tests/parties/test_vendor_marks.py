"""Port of src/lib/vendor-marks/__tests__/match.test.ts: the server half, the match and the titles. The cases about a
mark's path, colours and contrast are the web's (apps/web/src/lib/vendor-marks/match.test.ts)."""

import pytest
from api.parties.vendor_marks import VENDOR_KEYS, vendor_key_for, vendor_look, vendor_look_for, vendor_tokens


def test_tokens_are_lower_case_without_accents_split_on_everything_that_is_not_a_letter_or_a_digit() -> None:
  assert vendor_tokens("OPENAI *CHATGPT SUBSCR") == ["openai", "chatgpt", "subscr"]
  assert vendor_tokens("Kjell & Company") == ["kjell", "company"]
  assert vendor_tokens("APPLE.COM/BILL") == ["apple", "com", "bill"]
  assert vendor_tokens("Hemköp Södermalm") == ["hemkop", "sodermalm"]
  assert vendor_tokens("  ") == []


@pytest.mark.parametrize(
  ("name", "key"),
  [
    ("Telia Sverige AB", "telia"),
    ("Telia Company AB", "telia"),
    ("OpenAI, L.L.C.", "openai"),
    ("OpenAI Ireland Ltd", "openai"),
    ("Google Ireland Limited", "google"),
    ("Google Workspace", "google"),
    ("Google Cloud EMEA Limited", "googlecloud"),
    ("Google Ads", "googleads"),
    ("Hetzner Online GmbH", "hetzner"),
    ("Clas Ohlson AB", "clasohlson"),
    ("Kjell & Company", "kjell"),
    ("Kjell & Co Elektronik AB", "kjell"),
    ("Circle K Sverige AB", "circlek"),
    ("Vattenfall AB", "vattenfall"),
    ("Folksam ömsesidig sakförsäkring", "folksam"),
    ("Securitas Sverige AB", "securitas"),
    ("PostNord Sverige AB", "postnord"),
    ("Anthropic, PBC", "anthropic"),
    ("GitHub, Inc.", "github"),
    ("Atlassian Pty Ltd", "atlassian"),
    ("Figma, Inc.", "figma"),
    ("Notion Labs, Inc.", "notion"),
    ("Dropbox International Unlimited Company", "dropbox"),
    ("DigitalOcean, LLC", "digitalocean"),
    ("Vercel Inc.", "vercel"),
    ("Cloudflare, Inc.", "cloudflare"),
    ("HubSpot Ireland Limited", "hubspot"),
    ("Meta Platforms Ireland Ltd", "meta"),
    ("Uber B.V.", "uber"),
    ("Bolt Operations OÜ", "bolt"),
    ("Klarna Bank AB", "klarna"),
    ("PayPal (Europe) S.à r.l. et Cie, S.C.A.", "paypal"),
    ("Stripe Payments Europe, Ltd.", "stripe"),
    ("Shopify International Limited", "shopify"),
    ("IKEA AB", "ikea"),
    ("Telenor Sverige AB", "telenor"),
    ("Microsoft Ireland Operations Ltd", "microsoft"),
    ("Adobe Systems Software Ireland Ltd", "adobe"),
    ("Slack Technologies Limited", "slack"),
    ("Canva Pty Ltd", "canva"),
    ("LinkedIn Ireland Unlimited Company", "linkedin"),
    ("Amazon Web Services EMEA SARL", "aws"),
    ("Kivra AB", "kivra"),
    ("Billo AB", "billo"),
    ("ICA Supermarket Hornstull", "ica"),
    ("SJ AB", "sj"),
    ("OKQ8 Scandinavia AB", "okq8"),
    ("Preem AB", "preem"),
    ("Tele2 Sverige AB", "tele2"),
    ("Espresso House Sweden AB", "espressohouse"),
  ],
)
def test_reads_a_supplier_name_off_a_document(name: str, key: str) -> None:
  assert vendor_key_for(name) == key


@pytest.mark.parametrize(
  ("text", "key"),
  [
    ("OPENAI *CHATGPT SUBSCR", "openai"),
    ("TELIA SVERIGE AB", "telia"),
    ("GOOGLE *WORKSPACE", "google"),
    ("GOOGLE*GSUITE_EXEMPEL", "google"),
    ("GOOGLE *CLOUD 4ZX", "googlecloud"),
    ("HETZNER ONLINE GMBH", "hetzner"),
    ("CLAS OHLSON 1043", "clasohlson"),
    ("CLASOHLSON.COM", "clasohlson"),
    ("CIRCLE K 4471", "circlek"),
    ("AMZN Mktp SE", "amazon"),
    ("AMAZON.SE", "amazon"),
    ("AWS EMEA", "aws"),
    ("APPLE.COM/BILL", "apple"),
    ("ADOBE *CREATIVE CLD", "adobe"),
    ("SPOTIFYAB", "spotify"),
    ("ZOOM.US 888-799-9666", "zoom"),
    ("UBER *TRIP", "uber"),
    ("UBER *EATS", "uber"),
    ("BOLT.EU/O/2210", "bolt"),
    ("FACEBK *8XKQ2", "facebook"),
    ("MSFT * E0300ABC", "microsoft"),
    ("SQSP* INV12345", "squarespace"),
    ("CLAUDE.AI SUBSCRIPTION", "claude"),
    ("ICA NARA KVARNBY", "ica"),
    ("MAXI ICA STORMARKNAD", "ica"),
    ("OKQ8 TORSLANDA", "okq8"),
    ("TANKAT OKQ8 KUNGSBACKA", "okq8"),
    ("COOP KONSUM ODENPLAN", "coop"),
    ("SJ.SE", "sj"),
    ("WHATSAPP", "whatsapp"),
    ("TRANSFERWISE", "wise"),
  ],
)
def test_reads_a_bank_text_or_a_merchant_name(text: str, key: str) -> None:
  assert vendor_key_for(text) == key


def test_reads_the_merchant_behind_a_processor_never_the_processor() -> None:
  assert vendor_key_for("PAYPAL *SPOTIFY") == "spotify"
  assert vendor_key_for("KLARNA*IKEA") == "ikea"
  assert vendor_key_for("PAYPAL *ADOBE SYSTEMS") == "adobe"


def test_names_nobody_when_the_merchant_behind_a_processor_is_not_known() -> None:
  assert vendor_key_for("SUMUP *KAFFEBAREN") is None
  assert vendor_key_for("PAYPAL *ACMEWIDGETS") is None
  assert vendor_key_for("PAYPAL *KLARNA") is None


def test_reads_a_processor_named_on_its_own_as_itself() -> None:
  assert vendor_key_for("PAYPAL EUROPE") == "paypal"
  assert vendor_key_for("Stripe") == "stripe"


def test_prefers_the_longer_name() -> None:
  assert vendor_key_for("Google Cloud") == "googlecloud"
  assert vendor_key_for("Amazon Web Services") == "aws"
  assert vendor_key_for("Google Ads Ireland") == "googleads"


@pytest.mark.parametrize(
  "text",
  [
    "MUSICA AB",
    "AFRICA TRADING",
    "Bolthuset AB",
    "Kafé Metamorfos",
    "Nordlys Hosting AB",
    "Byggmaterial Centrum",
    "Kontorsvaror i Väst AB",
    "SJÖSTRÖM BYGG AB",
    "Tre Kronor Bygg AB",
    "Ett, två, tre",
    "Sundsvall Uber Allt",
    "Wisex Konsult",
    "Zoomia Foto AB",
    "Lindqvist Revision",
    "Glans Städservice",
    "Kjell Andersson Måleri",
    "Pineapple Studio",
    "Canvas Reklam AB",
    "Notionella Partners",
    "Applegate Consulting",
    "Okänt dokument",
    "Faktura 2231 från Kontorsvaror i Väst",
  ],
)
def test_makes_no_false_match(text: str) -> None:
  assert vendor_key_for(text) is None


@pytest.mark.parametrize("text", [None, "", " * "])
def test_reads_nothing_into_nothing(text: str | None) -> None:
  assert vendor_key_for(text) is None


def test_every_key_has_one_look() -> None:
  assert len(set(VENDOR_KEYS)) == len(VENDOR_KEYS) == 89
  assert all(vendor_look(key) for key in VENDOR_KEYS)
  assert vendor_look("nobody") is None


def test_a_look_carries_the_vendors_own_title() -> None:
  assert vendor_look("hetzner") == {"kind": "mark", "key": "hetzner", "title": "Hetzner"}
  assert vendor_look("telia") == {"kind": "monogram", "key": "telia", "title": "Telia"}


def test_looks_a_name_up_and_has_nothing_for_a_name_it_does_not_know() -> None:
  look = vendor_look_for("TELIA SVERIGE AB")
  assert look and look["key"] == "telia"
  assert vendor_look_for("Nordlys Hosting AB") is None
