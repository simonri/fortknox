"""Hostname normalization for user-entered email domains; port of src/lib/email/domain-name.ts.

Accepts what users actually paste ("Faktura.Hansbolag.SE.", a full URL, or an email address) and reduces it to a
lowercased, punycoded hostname, or None when no valid hostname can be extracted.
"""

import re
from email.utils import parseaddr

from api.common.whatwg_url import domain_to_ascii, url_hostname
from api.common.zod import js_trim
from api.settings import settings

_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://")
_EDGE_DOTS = re.compile(r"^\.+|\.+$")
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_HAS_LETTER = re.compile(r"[a-z]")


def normalize_domain_name(raw: str | None) -> str | None:
  value = js_trim(raw or "").lower()
  value = _SCHEME.sub("", value, count=1)  # strip scheme
  value = value.split("/")[0].split("?")[0]
  at = value.rfind("@")
  if at != -1:
    value = value[at + 1 :]
  value = _EDGE_DOTS.sub("", value)
  if not value:
    return None
  # IDN -> punycode (blåbär.se -> xn--blbr-noae.se); "" when the input is not a valid domain.
  ascii_domain = domain_to_ascii(value)
  if not ascii_domain:
    return None
  return ascii_domain if is_valid_hostname(ascii_domain) else None


def is_valid_hostname(domain: str) -> bool:
  if len(domain) < 4 or len(domain) > 253:
    return False
  labels = domain.split(".")
  if len(labels) < 2:
    return False
  if not all(_LABEL.fullmatch(label) for label in labels):
    return False
  # TLD must contain a letter: rejects IP addresses and all-numeric TLDs.
  return _HAS_LETTER.search(labels[-1]) is not None


def _hostname_of(value: str) -> str | None:
  """`new URL(value).hostname.toLowerCase() || null`, for the app's own base URL (WHATWG: an IDN host comes back
  punycoded and an IPv6 host in brackets, the forms normalize_domain_name produces)."""
  if not value:
    return None
  host = url_hostname(value)
  return host.lower() if host else None


def _platform_from_address() -> str:
  """The platform sender address (Accounted's RESEND_FROM_EMAIL). FORTKNOX_MAIL_FROM is a display form
  ("Fortknox <noreply@fortknox.example>"), so the bare address is taken out of it first."""
  return parseaddr(settings.MAIL_FROM)[1] or settings.MAIL_FROM


def reserved_sender_domains() -> list[str]:
  """Domains no tenant may ever send as: the platform's own sender domain (FORTKNOX_MAIL_FROM), the shared inbound
  domain (FORTKNOX_MAIL_INBOUND_DOMAIN) and the app host (FORTKNOX_FRONTEND_BASE_URL), plus their subdomains. Read
  from settings on every call."""
  reserved: list[str] = []
  from_address = _platform_from_address()
  from_domain = normalize_domain_name(from_address) if from_address else None
  if from_domain:
    reserved.append(from_domain)
  inbound = settings.MAIL_INBOUND_DOMAIN.lower()
  if inbound:
    reserved.append(inbound)
  app_host = _hostname_of(settings.FRONTEND_BASE_URL)
  if app_host:
    reserved.append(app_host)
  return reserved


def is_reserved_sender_domain(domain: str) -> bool:
  """True when `domain` is a reserved platform domain or a subdomain of one."""
  d = domain.lower()
  return any(d == r or d.endswith(f".{r}") for r in reserved_sender_domains())


# Local part of a sender address: conservative dot-atom subset, lowercase. Dots may only separate atoms (RFC 5322
# dot-atom): no leading, trailing or consecutive dots. Mirrored by the CHECK constraint on
# company_sending_domains.sender_local_part.
SENDER_LOCAL_PART_PATTERN = re.compile(r"^[a-z0-9_-]+(\.[a-z0-9_-]+)*$")
_SENDER_LOCAL_PART_MAX_LENGTH = 64


def normalize_sender_local_part(raw: str | None) -> str | None:
  value = js_trim(raw or "").lower()
  if len(value) == 0 or len(value) > _SENDER_LOCAL_PART_MAX_LENGTH:
    return None
  # fullmatch: Python's `$` also matches before a trailing newline, JS's does not.
  return value if SENDER_LOCAL_PART_PATTERN.fullmatch(value) else None
