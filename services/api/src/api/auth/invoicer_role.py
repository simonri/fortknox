"""The invoicing-only company role (src/lib/auth/invoicer-role.ts, auth.api.04's row).

Ported ahead by tenancy.delta.03 for the portfolio scope (api.teams.portfolio.resolve_company_scope): the role constant
and its one-line test, as the TS spells them. The page list and is_invoicer_page_path are ported ahead by
tenancy.delta.07 for the start page (api.companies.start_page). The API scopes and roleAllowsScope are copied for the
events feed (stubs/events.csv; RULINGS ruling 1). is_bookkeeping_writer_role is ported ahead by tenancy.api.05 for the
byrå tasks (api.teams.tasks). auth.api.04 brings the route list with the file.
"""

import re

INVOICER_ROLE = "invoicer"

INVOICER_API_SCOPES: tuple[str, ...] = (
  "customers:read",
  "customers:write",
  "invoices:read",
  "invoices:draft",
  "invoices:write",
  "articles:read",
  "articles:write",
)
"""The API scopes an invoicer membership may use: customers, invoices and articles."""


def is_invoicer_role(role: str | None) -> bool:
  return role == INVOICER_ROLE


def is_bookkeeping_writer_role(role: str | None) -> bool:
  """The roles that write bookkeeping for a company: owner, admin and member (not viewer, not invoicer)."""
  return role in ("owner", "admin", "member")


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


def role_allows_scope(role: str | None, scope: str | None) -> bool:
  """Every role but invoicer may (the key's own scopes still apply). An invoicer may only use the INVOICER_API_SCOPES;
  a door with no scope or one that only needs any valid key ('authenticated') is refused."""
  if not is_invoicer_role(role):
    return True
  return scope is not None and scope != "authenticated" and scope in INVOICER_API_SCOPES
