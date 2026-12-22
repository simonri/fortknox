"""The curated, reviewed part of vendor-logo resolution: which website a vendor name means, for the vendors companies most
often share (port of src/lib/vendor-logos/aliases.ts).

Two lists, both public brand facts:

- VENDOR_KEY_DOMAINS: a domain for every vendor the built-in marks know (api.parties.vendor_marks), so the same matcher
  that picks a mark also names the site. None where the vendor is excluded from fetching (a bank, a mail or invoice
  platform) or its site is not a brand site.
- MERCHANT_ALIASES: brands outside the marks and outside the counterparty directory seed, from the merchants that three
  or more companies pay (read-only count, 2026-10-17). Only clear brands: never a person, never a name only one company
  uses.

Matching is the vendor-marks rule: whole words, a phrase anywhere, a word of five letters or more anywhere, a shorter
word only first in the text.
"""

from collections.abc import Sequence

from api.parties.vendor_marks import SHORT, VendorKey, phrase_at, vendor_key_for, vendor_tokens

VENDOR_KEY_DOMAINS: dict[VendorKey, str | None] = {
  # Marks
  "1password": "1password.com",
  "airbnb": "airbnb.com",
  "anthropic": "anthropic.com",
  "apple": "apple.com",
  "atlassian": "atlassian.com",
  "bookingdotcom": "booking.com",
  "calendly": "calendly.com",
  "claude": "claude.ai",
  "cloudflare": "cloudflare.com",
  "cursor": "cursor.com",
  "deepl": "deepl.com",
  "digitalocean": "digitalocean.com",
  "dropbox": "dropbox.com",
  "facebook": "facebook.com",
  "figma": "figma.com",
  "fiverr": "fiverr.com",
  "github": "github.com",
  "gmail": None,  # free-mail; the door, not a vendor
  "godaddy": "godaddy.com",
  "google": "google.com",
  "googleads": "google.com",
  "googlecloud": "google.com",
  "grammarly": "grammarly.com",
  "hetzner": "hetzner.com",
  "hubspot": "hubspot.com",
  "ikea": "ikea.com",
  "jetbrains": "jetbrains.com",
  "klarna": None,  # bank logos
  "lidl": "lidl.se",
  "linear": "linear.app",
  "mailchimp": "mailchimp.com",
  "mediamarkt": "mediamarkt.se",
  "meta": "meta.com",
  "miro": "miro.com",
  "norwegian": "norwegian.com",
  "notion": "notion.com",
  "ovh": "ovhcloud.com",
  "paypal": None,  # bank logos
  "perplexity": "perplexity.ai",
  "proton": None,  # proton.me is a free-mail domain
  "revolut": None,  # bank
  "ryanair": "ryanair.com",
  "shopify": "shopify.com",
  "spotify": "spotify.com",
  "squarespace": "squarespace.com",
  "stripe": None,  # bank logos
  "sumup": "sumup.com",
  "supabase": "supabase.com",
  "telenor": "telenor.se",
  "tesla": "tesla.com",
  "uber": "uber.com",
  "upwork": "upwork.com",
  "vercel": "vercel.com",
  "webflow": "webflow.com",
  "whatsapp": "whatsapp.com",
  "wise": None,  # bank
  "wix": "wix.com",
  "zoom": "zoom.com",
  # Monograms
  "telia": "telia.se",
  "tele2": "tele2.se",
  "tre": "tre.se",
  "vattenfall": "vattenfall.se",
  "clasohlson": "clasohlson.com",
  "circlek": "circlek.se",
  "kjell": "kjell.com",
  "folksam": "folksam.se",
  "securitas": "securitas.se",
  "preem": "preem.se",
  "okq8": "okq8.se",
  "ica": "ica.se",
  "coop": "coop.se",
  "postnord": "postnord.se",
  "sj": "sj.se",
  "biltema": "biltema.se",
  "byggmax": "byggmax.se",
  "apoteket": "apoteket.se",
  "espressohouse": "espressohouse.com",
  "kivra": None,  # sends on behalf of others
  "peppol": None,  # a network, not a vendor
  "billo": None,  # invoices on behalf of others
  "openai": "openai.com",
  "amazon": "amazon.se",
  "aws": "amazon.com",
  "adobe": "adobe.com",
  "slack": "slack.com",
  "canva": "canva.com",
  "linkedin": "linkedin.com",
  "microsoft": "microsoft.com",
  "bolt": "bolt.eu",
}

# Brands the marks and the directory seed do not cover: the domain and the names it goes by, lower case, words separated
# by spaces.
MERCHANT_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
  ("wework.com", ("wework",)),
  ("hallon.se", ("hallon",)),
  ("shipmondo.com", ("shipmondo",)),
  ("inleed.se", ("inleed",)),
  ("glesys.com", ("glesys",)),
  ("intrum.com", ("intrum",)),
  ("walley.se", ("walley",)),
  ("proshop.se", ("proshop",)),
  ("render.com", ("render com",)),
  ("ingrammicro.com", ("ingram micro",)),
  ("fora.se", ("fora ab",)),
  ("jlcpcb.com", ("jlcpcb",)),
  ("byteplus.com", ("byteplus",)),
  ("ahlsell.se", ("ahlsell",)),
  ("cinode.com", ("cinode",)),
  ("electrokit.com", ("electrokit",)),
  ("hostinger.com", ("hostinger",)),
  ("openrouter.ai", ("openrouter",)),
  ("fastmail.com", ("fastmail",)),
  ("x.ai", ("xai", "grok")),
  ("x.com", ("x corp",)),
  ("goteborgenergi.se", ("goteborg energi", "göteborg energi")),
  ("strato.de", ("strato",)),
  ("hostup.se", ("hostup",)),
  ("oderland.se", ("oderland",)),
  ("conrad.se", ("conrad elektronik",)),
  ("starlink.com", ("starlink",)),
  ("teamviewer.com", ("teamviewer",)),
  ("thomann.de", ("thomann",)),
  ("linear.app", ("linear software",)),
  ("amazon.se", ("amazonretail",)),
  ("accounted.se", ("accounted",)),
)

_COMPILED = tuple((domain, vendor_tokens(name)) for domain, names in MERCHANT_ALIASES for name in names)


def _match_at(alias: Sequence[str], tokens: Sequence[str]) -> int:
  if len(alias) != 1:
    return phrase_at(alias, tokens)
  word = alias[0]
  if len(word) <= SHORT:
    return 0 if tokens[0] == word else -1
  return tokens.index(word) if word in tokens else -1


def merchant_alias_domain(text: str | None) -> str | None:
  """The curated merchant domain a text names, or None. The longest alias wins, then the earliest."""
  tokens = vendor_tokens(text) if text else []
  if not tokens:
    return None
  best: tuple[tuple[int, int, int], str] | None = None
  for domain, alias in _COMPILED:
    at = _match_at(alias, tokens)
    if at < 0:
      continue
    rank = (len(alias), len("".join(alias)), -at)
    if best is None or rank > best[0]:
      best = (rank, domain)
  return best[1] if best else None


def vendor_key_domain(text: str | None) -> str | None:
  """The domain of the vendor the built-in marks' matcher reads in a text, or None."""
  key = vendor_key_for(text)
  return VENDOR_KEY_DOMAINS[key] if key else None


def curated_domains() -> list[str]:
  """Every curated domain, for queueing them before any company names one."""
  return list(dict.fromkeys(d for d in (*VENDOR_KEY_DOMAINS.values(), *(domain for domain, _ in MERCHANT_ALIASES)) if d))
