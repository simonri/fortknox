"""Which website a counterpart is, for its logo (port of src/lib/vendor-logos/resolve.ts). Pure.

Strongest evidence first:

a. a host written in the text itself ("APPLE.COM/BILL", "INET.SE", "WWW.CINODE.COM"), common TLDs only; a host the
   counterparty directory seed names outright ("msbill.info" is Microsoft) is read as the seed says;
b. the counterparty directory seed's logo domain (api.parties.directory_seed);
c. the curated aliases (aliases.py): the built-in marks' matcher with a domain per vendor, then the merchant list;
d. a supplier's mail address or a document's sender, only when the domain's main label is the counterpart's own name
   ("telia.se" for "Telia Sverige AB"; never "billogram.com" for "Hallon").

A domain on the exclusion list (excluded.py) is never an answer at any step. A domain is never guessed from a name alone.

A payment processor written in front of the merchant ("PADDLE.NET* FASTMAIL", "SVEA*EDEKLARERA.SE", "MOL*RINKEL B V") is
only how it was paid: the text behind the star is read, and nothing when it names no site we know.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

from api.common.zod import compile_js_regex, js_trim
from api.parties.directory import match_seed_text
from api.parties.directory_seed import DIRECTORY_SEED
from api.parties.vendor_logos.aliases import merchant_alias_domain, vendor_key_domain
from api.parties.vendor_logos.domain import email_domain, hosts_in_text, main_label, registrable_domain
from api.parties.vendor_logos.excluded import is_excluded_domain
from api.parties.vendor_marks import vendor_tokens

type DomainSource = Literal["text", "directory", "alias", "email"]


@dataclass(frozen=True, slots=True)
class ResolvedDomain:
  domain: str
  source: DomainSource


# fmt: off
# Processors that write their own name before the merchant's, with a star between.
_PROCESSOR_FRONTS = frozenset({
  "paypal", "pp", "klarna", "stripe", "sumup", "zettle", "izettle", "paddle", "paddle net", "paddle com",
  "mol", "mollie", "svea", "sq", "square", "fs", "fastspring", "dri", "2co", "lemsqzy", "nets", "bambora", "adyen",
})

# Name words that never identify a brand on their own.
_GENERIC_NAME_TOKENS = frozenset({
  "ab", "abp", "hb", "kb", "publ", "aktiebolag", "handelsbolag", "kommanditbolag", "ef", "inc", "ltd", "llc", "gmbh",
  "ag", "as", "asa", "oy", "oyj", "aps", "bv", "nv", "sa", "sarl", "srl", "plc", "co", "corp", "company", "limited",
  "sverige", "sweden", "svenska", "swedish", "nordic", "nordics", "scandinavia", "europe", "international", "group",
  "holding", "the", "och", "and", "of", "i", "filial", "kundservice", "faktura", "invoice", "billing", "info",
})
# fmt: on

_STARRED = compile_js_regex(r"^\s*([^*]{1,40}?)\s*\*\s*(.+)$")
_HOST_PATTERN = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+")

# Seed hosts written as patterns ("msbill.info", "paddle.net"), to the seed's own logo domain.
_SEED_HOSTS = {p: entry.logo_domain for entry in DIRECTORY_SEED if entry.logo_domain for p in entry.patterns if _HOST_PATTERN.fullmatch(p)}


def _behind_processor(text: str) -> str:
  """The text to read: what follows a payment processor's star, or the text itself."""
  m = _STARRED.search(text)
  return m[2] if m and " ".join(vendor_tokens(m[1])) in _PROCESSOR_FRONTS else text


def _usable(domain: str | None) -> str | None:
  d = registrable_domain(domain)
  return d if d and not is_excluded_domain(d) else None


def _from_hosts(text: str) -> str | None:
  return next((d for host in hosts_in_text(text) if (d := _usable(_SEED_HOSTS.get(host, host)))), None)


def _from_seed(text: str) -> str | None:
  entry = match_seed_text(text)
  return _usable(entry.logo_domain) if entry else None


def _from_aliases(text: str) -> str | None:
  return _usable(vendor_key_domain(text)) or _usable(merchant_alias_domain(text))


def domain_matches_name(domain: str, name: str | None) -> bool:
  """Whether a domain's main label is the counterpart's own name: one of its words ("telia" in "Telia Sverige AB"), or two
  or three of its words run together ("clasohlson" for "Clas Ohlson"). Hyphens in the label are ignored
  ("kjell-och-company")."""
  label = main_label(domain).replace("-", "")
  if not name or len(label) < 2:
    return False
  tokens = vendor_tokens(name)
  return any(
    tokens[i] not in _GENERIC_NAME_TOKENS and label in ("".join(tokens[i:j]) for j in range(i + 1, min(len(tokens), i + 3) + 1)) for i in range(len(tokens))
  )


_TEXT_STEPS: tuple[tuple[DomainSource, Callable[[str], str | None]], ...] = (("text", _from_hosts), ("directory", _from_seed), ("alias", _from_aliases))


def resolve_vendor_domain(name: str | None, *, texts: Sequence[str | None] = (), emails: Sequence[str | None] = ()) -> ResolvedDomain | None:
  """The website a counterpart is, and on what evidence, or None. `name` is the counterpart's name as shown (a supplier
  name, a bank merchant name), `texts` more text about it (the bank row's own text), `emails` the mail addresses its
  documents came from or its supplier record holds."""
  trimmed = dict.fromkeys(t for raw in (name, *texts) if raw and (t := js_trim(raw)))
  readable = [_behind_processor(t) for t in trimmed]
  for source, read in _TEXT_STEPS:
    for t in readable:
      if domain := read(t):
        return ResolvedDomain(domain, source)
  for email in emails:
    if (domain := _usable(email_domain(email))) and domain_matches_name(domain, name):
      return ResolvedDomain(domain, "email")
  return None
