"""Hosts and registrable domains, for vendor logos (port of src/lib/vendor-logos/domain.ts). Pure.

A vendor's logo is keyed by its registrable domain ("telia.se"), the host a person would type, never a subdomain
("www.", "pending.uber.com", "cloud.google.com" all key their parent): one icon per brand, fetched once.
"""

import re

from api.common.zod import compile_js_regex, js_trim

# Top-level domains a vendor host written in a bank text may end in. A host in free text is only believed with one of
# these: "1.5" or "AB.SE"-shaped noise must not become a domain, and an exotic TLD in a bank row is more often a
# reference than a website.
# fmt: off
COMMON_TLDS = frozenset({
  "se", "com", "io", "ai", "app", "net", "nu", "dev", "co", "org", "eu", "de", "no", "dk", "fi", "uk",
  "nl", "fr", "es", "it", "at", "ch", "be", "ie", "pl", "ee", "is", "us", "me", "tv", "info", "shop",
  "store", "tech", "cloud", "so", "sh", "gg", "xyz", "biz",
})

# Public suffixes of two labels under a country code: the registrable domain under them has three labels ("bbc.co.uk").
# Only the common ones; a domain under an unlisted one keys its last two labels, which at worst shares one icon between
# two sites of one suffix and is never a fetch of a wrong host (the fetch goes to the domain as keyed).
_TWO_LABEL_SUFFIXES = frozenset({
  "co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "co.nz", "co.jp", "com.br", "co.za", "com.tr", "com.cn",
})

_LEGAL_FORM_LABELS = frozenset({
  "ab", "abp", "hb", "kb", "inc", "ltd", "llc", "gmbh", "as", "oy", "aps", "bv", "nv", "sa", "plc",
})
# fmt: on

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_IPV4 = re.compile(r"[0-9]{1,3}(?:\.[0-9]{1,3}){3}")
_TLD = re.compile(r"[a-z]{2,24}")
_WWW = re.compile(r"www[0-9]?\.")
_DIGITS = re.compile(r"[0-9]+")

# A host in free text: dot-separated labels, not glued to a word or an address on the left ("faktura@telia.se" is a mail
# address, read by email_domain), and not running on into more letters on the right.
_HOST_IN_TEXT = compile_js_regex(r"(?<![a-z0-9@._-])((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24})(?![a-z0-9-])", ignore_case=True)
_BRACKETED = compile_js_regex(r"<([^<>\s]+@[^<>\s]+)>")
_ADDRESS = compile_js_regex(r"""[^\s<>"',;]+@[^\s<>"',;]+""")


def registrable_domain(host: str | None, *, common_tlds_only: bool = False) -> str | None:
  """The registrable domain of a host, lower case, or None when it is not a plausible public host (an IP address, a
  single label, a bad label, a numeric TLD). With `common_tlds_only`, a TLD outside COMMON_TLDS is None too."""
  if not host:
    return None
  h = js_trim(host).lower().removesuffix(".")
  if not h or len(h) > 253 or _IPV4.fullmatch(h) or ":" in h:
    return None
  www = _WWW.match(h)
  labels = (h[www.end() :] if www else h).split(".")
  if len(labels) < 2 or not all(_LABEL.fullmatch(label) for label in labels):
    return None
  tld = labels[-1]
  if not _TLD.fullmatch(tld) or (common_tlds_only and tld not in COMMON_TLDS):
    return None
  take = 3 if ".".join(labels[-2:]) in _TWO_LABEL_SUFFIXES else 2
  return ".".join(labels[-take:]) if len(labels) >= take else None


def main_label(domain: str) -> str:
  """The label a brand is named by: "telia" for telia.se, "bbc" for bbc.co.uk."""
  labels = domain.split(".")
  take = 3 if ".".join(labels[-2:]) in _TWO_LABEL_SUFFIXES else 2
  return labels[-take] if len(labels) >= take else labels[0]


def hosts_in_text(text: str | None) -> list[str]:
  """The registrable domains of the hosts written in a text, in order of appearance, common TLDs only: "APPLE.COM/BILL"
  gives apple.com, "WWW.CINODE.COM" cinode.com, "UBR* PENDING.UBER.COM" uber.com, "SHIPMONDO.COM SE" shipmondo.com."""
  out: list[str] = []
  for m in _HOST_IN_TEXT.finditer(text or ""):
    domain = registrable_domain(m[1], common_tlds_only=True)
    if not domain or domain in out:
      continue
    # A main label of one letter, only digits ("3.se") or a legal form ("AB.SE") is noise in a bank text.
    label = main_label(domain)
    if len(label) < 2 or _DIGITS.fullmatch(label) or label in _LEGAL_FORM_LABELS:
      continue
    out.append(domain)
  return out


def email_domain(value: str | None) -> str | None:
  """The registrable domain of a mail address, from a bare address or a "Name <address>" header value, or None."""
  if not value:
    return None
  bracketed = _BRACKETED.search(value)
  found = bracketed or _ADDRESS.search(value)
  if not found:
    return None
  address = bracketed[1] if bracketed else found[0]
  return registrable_domain(address[address.rindex("@") + 1 :])
