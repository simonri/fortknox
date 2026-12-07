"""The invoicing-only company role (src/lib/auth/invoicer-role.ts, auth.api.04's row).

Ported ahead by tenancy.delta.03 for the portfolio scope (api.teams.portfolio.resolve_company_scope): only the role
constant and its one-line test, as the TS spells them. The page list and is_invoicer_page_path are ported ahead by
tenancy.delta.07 for the start page (api.companies.start_page). auth.api.04 brings the route list with the file.
"""

import re

INVOICER_ROLE = "invoicer"


def is_invoicer_role(role: str | None) -> bool:
  return role == INVOICER_ROLE


# Where an invoicer lands, and where a page outside INVOICER_PAGES sends them.
INVOICER_HOME = "/invoices"

# Every dashboard page an invoicer may open, `[id]` for a uuid path segment.
INVOICER_PAGES: tuple[str, ...] = (
  "/invoices",
  "/invoices/new",
  "/invoices/[id]",
  "/invoices/[id]/edit",
  "/quotes",
  "/customers",
  "/customers/[id]",
  "/articles",
  "/articles/[id]",
  "/sales-orders",
  "/sales-orders/new",
  "/sales-orders/[id]",
  "/sales-orders/[id]/edit",
  "/settings/account",
)

_UUID_SEGMENT = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"


def _pattern_to_regexp(pattern: str) -> re.Pattern[str]:
  escaped = _UUID_SEGMENT.join(re.sub(r"([.*+?^${}()|\\])", r"\\\1", part) for part in pattern.split("[id]"))
  # The TS anchors with ^...$; fullmatch is that without Python's `$` also matching before a trailing newline.
  return re.compile(f"{escaped}/?")


_PAGE_MATCHERS = tuple(_pattern_to_regexp(pattern) for pattern in INVOICER_PAGES)


def is_invoicer_page_path(pathname: str) -> bool:
  """May an invoicer open this dashboard page?"""
  return any(regexp.fullmatch(pathname) for regexp in _PAGE_MATCHERS)
