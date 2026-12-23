"""Bank logos for the reconciliation rail (port of src/lib/cash-accounts/bank-logos.ts).

Resolved by name (the connection's bank_name from the connect flow, falling back to the account name) against the brand
icons under apps/web/public/logos/banks/: the set covers every bank with a live connection in Accounted's production as
of 2026-08-24. No match (the small sparbanker, file-imported accounts) falls back to the monogram; that is a presentation
default, never an error.

The patterns are JS regexes without the u flag, so `\\b` is ASCII (re.ASCII): "Åseb" still has a word boundary before
"seb" in JS, as here.
"""

import re

_BANK_LOGO_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
  (re.compile(pattern, re.ASCII), slug)
  for pattern, slug in (
    (r"handelsbanken", "handelsbanken"),
    (r"swedbank", "swedbank"),
    (r"\bseb\b", "seb"),
    (r"nordea", "nordea"),
    (r"\blunar\b", "lunar"),
    (r"\bsvea\b", "svea"),
    (r"l[aä]nsf[oö]rs[aä]kringar", "lansforsakringar"),
    (r"revolut", "revolut"),
    (r"\bwise\b", "wise"),
    (r"danske", "danske"),
    (r"klarna", "klarna"),
    (r"northmill", "northmill"),
    (r"paypal", "paypal"),
    (r"stripe", "stripe"),
  )
)

BANK_LOGO_SLUGS: tuple[str, ...] = tuple(slug for _, slug in _BANK_LOGO_PATTERNS)


def bank_logo_url(*names: str | None) -> str | None:
  """First matching brand icon for any of the candidate names (checked in order), or None for the monogram fallback."""
  for name in names:
    if not name:
      continue
    haystack = name.lower()
    for pattern, slug in _BANK_LOGO_PATTERNS:
      if pattern.search(haystack):
        return f"/logos/banks/{slug}.png"
  return None
