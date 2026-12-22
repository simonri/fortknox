"""Known vendors: which vendor a name is and its own spelling (port of src/lib/vendor-marks). The marks' shapes and colours
are drawn by the web alone (apps/web/src/lib/vendor-marks); the server reads the match and the title.

A supplier name as read off a document ("Telia Sverige AB"), a bank row's text ("OPENAI *CHATGPT SUBSCR", "AMZN Mktp SE")
or a merchant name ("Clas Ohlson") to the key of its mark or monogram. Conservative: a wrong logo on a payment is worse
than no logo, so a name matches only on whole words, in this order of care:

- a phrase of two or more words matches anywhere ("google cloud");
- a single word of five letters or more matches anywhere as a whole word, and from seven letters also with a tail glued
  on ("SPOTIFYAB");
- a word of four letters or less ("ica", "sj", "bolt", "meta") matches only as the first word of the name, where a brand
  name stands in a bank text, unless it is in _ANYWHERE (it cannot be a word: "okq8").

The longest match wins; between equals, the earliest. A payment processor in front of a merchant ("PAYPAL *SPOTIFY",
"KLARNA*IKEA") is only the way it was paid: the merchant behind it is the answer, and nobody when the merchant is not
known. Named on its own ("Klarna Bank AB") it is itself.
"""

import re
import unicodedata
from collections.abc import Sequence
from typing import Literal, TypedDict

from api.common.zod import compile_js_regex

type VendorKey = str


class VendorLook(TypedDict):
  """How a known vendor is shown, as far as the server reads it."""

  kind: Literal["mark", "monogram"]
  key: VendorKey
  title: str


# The vendors with a mark (Simple Icons, CC0), by the vendor's name as Simple Icons titles it.
_MARK_TITLES: dict[VendorKey, str] = {
  "1password": "1Password",
  "airbnb": "Airbnb",
  "anthropic": "Anthropic",
  "apple": "Apple",
  "atlassian": "Atlassian",
  "bookingdotcom": "Booking.com",
  "calendly": "Calendly",
  "claude": "Claude",
  "cloudflare": "Cloudflare",
  "cursor": "Cursor",
  "deepl": "DeepL",
  "digitalocean": "DigitalOcean",
  "dropbox": "Dropbox",
  "facebook": "Facebook",
  "figma": "Figma",
  "fiverr": "Fiverr",
  "github": "GitHub",
  "gmail": "Gmail",
  "godaddy": "GoDaddy",
  "google": "Google",
  "googleads": "Google Ads",
  "googlecloud": "Google Cloud",
  "grammarly": "Grammarly",
  "hetzner": "Hetzner",
  "hubspot": "HubSpot",
  "ikea": "IKEA",
  "jetbrains": "JetBrains",
  "klarna": "Klarna",
  "lidl": "Lidl",
  "linear": "Linear",
  "mailchimp": "MailChimp",
  "mediamarkt": "MediaMarkt",
  "meta": "Meta",
  "miro": "Miro",
  "norwegian": "Norwegian",
  "notion": "Notion",
  "ovh": "OVH",
  "paypal": "PayPal",
  "perplexity": "Perplexity",
  "proton": "Proton",
  "revolut": "Revolut",
  "ryanair": "Ryanair",
  "shopify": "Shopify",
  "spotify": "Spotify",
  "squarespace": "Squarespace",
  "stripe": "Stripe",
  "sumup": "SumUp",
  "supabase": "Supabase",
  "telenor": "Telenor",
  "tesla": "Tesla",
  "uber": "Uber",
  "upwork": "Upwork",
  "vercel": "Vercel",
  "webflow": "Webflow",
  "whatsapp": "WhatsApp",
  "wise": "Wise",
  "wix": "Wix",
  "zoom": "Zoom",
}

# The vendors drawn as a monogram, by the vendor's name as a person reads it.
_MONOGRAM_TITLES: dict[VendorKey, str] = {
  "telia": "Telia",
  "tele2": "Tele2",
  "tre": "Tre",
  "vattenfall": "Vattenfall",
  "clasohlson": "Clas Ohlson",
  "circlek": "Circle K",
  "kjell": "Kjell & Company",
  "folksam": "Folksam",
  "securitas": "Securitas",
  "preem": "Preem",
  "okq8": "OKQ8",
  "ica": "ICA",
  "coop": "Coop",
  "postnord": "PostNord",
  "sj": "SJ",
  "biltema": "Biltema",
  "byggmax": "Byggmax",
  "apoteket": "Apoteket",
  "espressohouse": "Espresso House",
  "kivra": "Kivra",
  "peppol": "Peppol",
  "billo": "Billo",
  "openai": "OpenAI",
  "amazon": "Amazon",
  "aws": "Amazon Web Services",
  "adobe": "Adobe",
  "slack": "Slack",
  "canva": "Canva",
  "linkedin": "LinkedIn",
  "microsoft": "Microsoft",
  "bolt": "Bolt",
}

# Every key the matcher can answer: each has a mark or a monogram.
VENDOR_KEYS: tuple[VendorKey, ...] = (*_MARK_TITLES, *_MONOGRAM_TITLES)

# The names each vendor goes by, lower case, words separated by spaces.
_ALIASES: dict[VendorKey, tuple[str, ...]] = {
  # Marks (Simple Icons)
  "1password": ("1password",),
  "airbnb": ("airbnb",),
  "anthropic": ("anthropic",),
  "apple": ("apple", "apple com", "itunes", "icloud", "app store"),
  "atlassian": ("atlassian",),
  "bookingdotcom": ("booking com",),
  "calendly": ("calendly",),
  "claude": ("claude ai", "claude com"),
  "cloudflare": ("cloudflare",),
  "cursor": ("cursor ai", "cursor sh", "anysphere"),
  "deepl": ("deepl",),
  "digitalocean": ("digitalocean", "digital ocean"),
  "dropbox": ("dropbox",),
  "facebook": ("facebook", "facebk"),
  "figma": ("figma",),
  "fiverr": ("fiverr",),
  "github": ("github",),
  "gmail": ("gmail",),
  "godaddy": ("godaddy",),
  "google": ("google", "google workspace", "gsuite", "g suite", "google ireland"),
  "googleads": ("google ads", "adwords", "google adwords"),
  "googlecloud": ("google cloud", "gcp"),
  "grammarly": ("grammarly",),
  "hetzner": ("hetzner",),
  "hubspot": ("hubspot",),
  "ikea": ("ikea",),
  "jetbrains": ("jetbrains",),
  "klarna": ("klarna",),
  "lidl": ("lidl",),
  "linear": ("linear app", "linear orbit"),
  "mailchimp": ("mailchimp", "mailchimp com", "intuit mailchimp"),
  "mediamarkt": ("mediamarkt", "media markt"),
  "meta": ("meta", "meta platforms", "meta ads"),
  "miro": ("miro", "miro com", "realtimeboard"),
  "norwegian": ("norwegian air", "norwegian air shuttle", "norwegian com"),
  "notion": ("notion", "notion so", "notion labs"),
  "ovh": ("ovh", "ovhcloud"),
  "paypal": ("paypal",),
  "perplexity": ("perplexity",),
  "proton": ("proton", "proton ag", "protonmail", "proton me"),
  "revolut": ("revolut",),
  "ryanair": ("ryanair",),
  "shopify": ("shopify",),
  "spotify": ("spotify",),
  "squarespace": ("squarespace", "sqsp"),
  "stripe": ("stripe", "stripe com"),
  "sumup": ("sumup",),
  "supabase": ("supabase",),
  "telenor": ("telenor",),
  "tesla": ("tesla", "tesla motors", "tesla supercharger"),
  "uber": ("uber", "uber bv", "uber trip", "uber eats", "uber com"),
  "upwork": ("upwork",),
  "vercel": ("vercel",),
  "webflow": ("webflow",),
  "whatsapp": ("whatsapp",),
  "wise": ("wise", "wise com", "transferwise", "wise europe"),
  "wix": ("wix", "wix com"),
  "zoom": ("zoom", "zoom us", "zoom com", "zoom video", "zoom communications"),
  # Monograms
  "telia": ("telia", "telia sverige", "telia company"),
  "tele2": ("tele2",),
  "tre": ("tre se", "hi3g", "hi3g access"),
  "vattenfall": ("vattenfall",),
  "clasohlson": ("clas ohlson", "clasohlson"),
  "circlek": ("circle k", "circlek"),
  "kjell": ("kjell company", "kjell co", "kjell och company", "kjellcompany"),
  "folksam": ("folksam",),
  "securitas": ("securitas",),
  "preem": ("preem",),
  "okq8": ("okq8",),
  "ica": ("ica", "ica maxi", "maxi ica", "ica kvantum", "ica supermarket", "ica nara", "ica sverige", "ica gruppen"),
  "coop": ("coop", "coop sverige", "coop konsum", "stora coop", "coop forum"),
  "postnord": ("postnord",),
  "sj": ("sj", "sj ab", "sj se"),
  "biltema": ("biltema",),
  "byggmax": ("byggmax",),
  "apoteket": ("apoteket",),
  "espressohouse": ("espresso house",),
  "kivra": ("kivra",),
  "peppol": ("peppol",),
  "billo": ("billo",),
  "openai": ("openai", "open ai", "chatgpt"),
  "amazon": ("amazon", "amzn", "amazon mktp", "amazon se", "amazon eu", "amazon prime"),
  "aws": ("aws", "amazon web services", "aws emea"),
  "adobe": ("adobe",),
  "slack": ("slack", "slack technologies", "slack com"),
  "canva": ("canva",),
  "linkedin": ("linkedin",),
  "microsoft": ("microsoft", "msft", "microsoft 365", "office 365", "outlook com"),
  "bolt": ("bolt", "bolt eu", "bolt technology", "bolt operations"),
}

# Short words allowed anywhere, not only first: they cannot be ordinary words.
_ANYWHERE = frozenset({"tele2", "okq8"})

# Payment processors that put their own name in front of the merchant's, with an asterisk between ("PAYPAL *ACME", "SUMUP
# *KAFFEBAREN").
_PROCESSORS = frozenset({"paypal", "klarna", "stripe", "sumup"})
_PROCESSOR_PREFIX = compile_js_regex(r"^\s*([a-z0-9][a-z0-9 .]*?)\s*\*\s*(.+)$", ignore_case=True)

_ACCENTS = re.compile("[\u0300-\u036f]")
_TOKEN = re.compile(r"[a-z0-9]+")


def vendor_tokens(text: str) -> list[str]:
  """Lower case, accents off, split on anything that is not a letter or a digit."""
  return _TOKEN.findall(_ACCENTS.sub("", unicodedata.normalize("NFD", text)).lower())


SHORT = 4
_GLUE_MIN = 7

_COMPILED = tuple((key, tuple(vendor_tokens(name)), name in _ANYWHERE) for key, names in _ALIASES.items() for name in names)


def phrase_at(words: Sequence[str], tokens: Sequence[str]) -> int:
  """Where `words` stand in a row in `tokens`, or -1."""
  if not words:
    return -1
  return next((i for i in range(len(tokens) - len(words) + 1) if all(tokens[i + j] == word for j, word in enumerate(words))), -1)


def _match_at(words: Sequence[str], anywhere: bool, tokens: Sequence[str]) -> int:
  if len(words) != 1:
    return phrase_at(words, tokens)
  word = words[0]
  if len(word) <= SHORT and not anywhere:
    return 0 if tokens and tokens[0] == word else -1
  return next((i for i, token in enumerate(tokens) if token == word or (len(word) >= _GLUE_MIN and token.startswith(word))), -1)


def _best_hit(tokens: Sequence[str], skip: frozenset[VendorKey] = frozenset()) -> VendorKey | None:
  """The key with the most words matched, then the most letters, then the earliest place."""
  best: tuple[tuple[int, int, int], VendorKey] | None = None
  for key, words, anywhere in _COMPILED:
    if key in skip:
      continue
    position = _match_at(words, anywhere, tokens)
    if position < 0:
      continue
    rank = (len(words), len("".join(words)), -position)
    if best is None or rank > best[0]:
      best = (rank, key)
  return best[1] if best else None


def vendor_key_for(text: str | None) -> VendorKey | None:
  """The vendor a name or a bank text names, or None. Short names are read only first in the text, so "ICA NARA" is ICA
  and "MUSICA AB" is nobody."""
  if not text:
    return None
  # "PAYPAL *SPOTIFY": the processor is how it was paid; the merchant behind it is who was paid.
  prefixed = _PROCESSOR_PREFIX.search(text)
  if prefixed and _best_hit(vendor_tokens(prefixed[1])) in _PROCESSORS:
    return _best_hit(vendor_tokens(prefixed[2]), _PROCESSORS)
  return _best_hit(vendor_tokens(text))


def vendor_look(key: VendorKey) -> VendorLook | None:
  """The known vendor behind a key, with its own title."""
  if key in _MARK_TITLES:
    return {"kind": "mark", "key": key, "title": _MARK_TITLES[key]}
  if key in _MONOGRAM_TITLES:
    return {"kind": "monogram", "key": key, "title": _MONOGRAM_TITLES[key]}
  return None


def vendor_look_for(name: str | None) -> VendorLook | None:
  """The look for whatever a name names, or None when it names no vendor the app knows."""
  key = vendor_key_for(name)
  return vendor_look(key) if key else None
