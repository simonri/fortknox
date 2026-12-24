"""Where a supplier keeps its invoices, as the company itself said so (port of src/lib/receipt-hunt/company-portals.ts,
ported early by purchasing.delta.06 for GET /extensions/ext/invoice-inbox/purchases).

The portal directory (portal_directory) knows a handful of global vendors. Every other supplier whose invoices wait
behind a login is known only to the company that pays it, so a person says it once, from the purchase in the Inkorg. The
row is stored per company (public.company_portals) and, like the directory, matched at read time: it answers for every
purchase from that supplier, earlier ones included.

Which purchases are "from that supplier": the key is the bank row's text folded as the Inkorg and the directory fold it,
normalize_for_match of the merchant name, else the text. The fold drops the legal form and the payment rail. A purchase
matches a company portal when its fold holds the portal's key as whole words. The key is stored, so a change to
normalize_for_match that drops or renames a word needs the keys folded again.

Pure: no session, no I/O.
"""

from collections.abc import Sequence
from typing import Literal, TypedDict

from api.common.whatwg_url import url_hostname, url_href, url_origin, url_pathname
from api.common.zod import compile_js_regex, js_trim
from api.documents.core_receipt_matcher import normalize_for_match
from api.expenses.receipt_hunt.portal_directory import lookup_portal
from api.expenses.receipt_hunt.select import can_have_email_receipt


class CompanyPortal(TypedDict):
  """One row of public.company_portals, as far as resolving reads it."""

  id: str
  counterparty_key: str
  vendor_name: str
  url: str


class ResolvedPortal(TypedDict):
  """Where a purchase's invoice waits: the company's own portal, else the directory's. `id` is the company portal's row,
  None for a directory entry (shared and curated, so nobody changes it from one company)."""

  vendor: str
  url: str
  note: str | None
  id: str | None


# A key shorter than this names nobody ("ab", "se"): it would claim half the bank statement.
MIN_PORTAL_KEY_LENGTH = 3

# Words that say how money moved, never who was paid: a key of these alone would claim every such row on the statement.
# Folded as normalize_for_match folds (no å, ä, ö).
_PAYMENT_WORDS = frozenset(
  """swish betalning betalningar payment payments kort kortbetalning kortkop inbetalning utbetalning insattning uttag
  transfer overforing bankgiro plusgiro giro bg pg faktura fakturor avgift avgifter fee fees internet via mobil""".split()
)

# The longest supplier name a portal carries: the `?view=portal:` value takes no more (lib/inkorg/items.ts).
MAX_PORTAL_VENDOR_LENGTH = 80

# The longest link stored.
MAX_PORTAL_URL_LENGTH = 2048


def portal_key_for(descriptor: str | None) -> str | None:
  """The counterparty key of a bank descriptor: what a company portal is stored under and matched by. None when the
  fold leaves too little to name anyone."""
  text = js_trim(descriptor) if descriptor else ""
  if not text:
    return None
  key = normalize_for_match(text)
  if len(key) < MIN_PORTAL_KEY_LENGTH or not any(ch.isalpha() for ch in key):
    return None
  if all(word in _PAYMENT_WORDS for word in key.split(" ")):
    return None
  return key


def resolve_portal(company_portals: Sequence[CompanyPortal], descriptor: str | None) -> ResolvedPortal | None:
  """Where the invoice behind a bank descriptor waits: the company's own portal first (the longest matching key wins),
  then the directory. Salary, tax and the like never get a portal: they have no invoice to fetch."""
  if not descriptor or not can_have_email_receipt(descriptor):
    return None
  folded = normalize_for_match(descriptor)
  own: CompanyPortal | None = None
  if folded:
    for portal in company_portals:
      key = portal["counterparty_key"]
      if f" {key} " in f" {folded} " and (own is None or len(key) > len(own["counterparty_key"])):
        own = portal
  if own is not None:
    return {"vendor": own["vendor_name"], "url": own["url"], "note": None, "id": str(own["id"])}
  entry = lookup_portal(descriptor)
  return {"vendor": entry.vendor, "url": entry.url, "note": entry.note, "id": None} if entry else None


# ── The link ─────────────────────────────────────────────────────────────────────────────────────────────────────


class PortalUrlOk(TypedDict):
  ok: Literal[True]
  url: str


class PortalUrlRefused(TypedDict):
  ok: Literal[False]


type PortalUrlResult = PortalUrlOk | PortalUrlRefused

_REFUSED: PortalUrlRefused = {"ok": False}
_WHITESPACE = compile_js_regex(r"\s")
# A scheme at the start of what was pasted: "https:", "javascript:", "data:".
_SCHEME = compile_js_regex(r"^([A-Za-z][A-Za-z0-9+.-]*):")
# "minasidor.telia.se:8443/..." is a host and a port, not a scheme.
_HOST_AND_PORT = compile_js_regex(r"^[^/?#@:\s]+\.[^/?#@:\s]+:[0-9]+(?:[/?#]|$)")
# A host of dot-separated labels: "minasidor.telia.se", never "localhost" or "telia.".
_DOTTED_HOST = compile_js_regex(r"^[^.]+(?:\.[^.]+)+$")


def normalize_portal_url(value: str | None) -> PortalUrlResult:
  """The link to store, from what a person pasted, or a refusal. https only: a link without a scheme gets https:// in
  front, http:// is moved to https://, any other scheme is refused. No user name or password, a host with a dot, no
  whitespace, at most 2048 characters. The query string is dropped, since that is where one-time tokens and sessions
  ride; the path and the fragment stay. A bare host keeps no trailing slash."""
  text = js_trim(value or "")
  if not text or len(text) > MAX_PORTAL_URL_LENGTH * 2 or _WHITESPACE.search(text):
    return _REFUSED

  if text.startswith("//"):
    text = f"https:{text}"
  else:
    scheme = _SCHEME.match(text)
    if scheme is None or _HOST_AND_PORT.match(text):
      text = f"https://{text}"
    elif scheme.group(1).lower() == "http":
      text = f"https:{text[scheme.end() :]}"
    elif scheme.group(1).lower() != "https":
      return _REFUSED

  href, origin, host = url_href(text), url_origin(text), url_hostname(text)
  if href is None or origin is None or host is None:
    return _REFUSED
  # Credentials sit between the scheme and the host in the serialized link, so without any the origin is followed by the
  # path's "/". The "/" matters: a user name can start with the host itself ("https://telia.se:pw@telia.se/").
  if not href.startswith(origin + "/") or not _DOTTED_HOST.match(host):
    return _REFUSED
  # url.search = '' on the parsed link (a "?" inside the fragment is not a query).
  before_fragment, hash_mark, fragment = href.partition("#")
  href = before_fragment.split("?", 1)[0] + hash_mark + fragment
  if url_pathname(text) == "/" and not fragment and href.endswith("/"):
    href = href[:-1]
  if len(href) > MAX_PORTAL_URL_LENGTH:
    return _REFUSED
  return {"ok": True, "url": href}
