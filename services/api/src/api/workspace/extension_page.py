"""What an extension workspace's address shows (the server half of src/app/(dashboard)/e/[sector]/[slug]/page.tsx).

The page decided on the server, before it rendered, between a redirect, not found, the sandbox lock, the paywall and the
workspace; here GET /e/{sector}/{slug} answers that decision and the web route acts on it.
"""

from typing import Any, Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.auth.invoicer_role import INVOICER_HOME, is_invoicer_role
from api.companies.capabilities import has_capability
from api.companies.entitlement_keys import extension_locked_in_sandbox, required_capability_for_extension
from api.documents import inbox_page, repository
from api.documents.inbox_page import RouteQuery
from api.integrations.sectors import get_extension_definition
from api.integrations.types import ExtensionDefinition

type Shown = Literal["redirect", "not_found", "sandbox_lock", "paywall", "workspace"]


class ExtensionPage(TypedDict):
  shown: Shown
  # Where the request goes instead; only with `redirect`.
  href: str | None
  # The extension's manifest entry; None with `redirect` and `not_found`.
  definition: ExtensionDefinition | None


def _page(shown: Shown, *, href: str | None = None, definition: ExtensionDefinition | None = None) -> ExtensionPage:
  return {"shown": shown, "href": href, "definition": definition}


async def extension_page(session: AsyncSession, *, company_id: UUID | None, role: str | None, sector: str, slug: str, query: RouteQuery) -> ExtensionPage:
  """`role` is the caller's in the active company; `query` the page's own, a repeated parameter as a list."""
  # An invoicer goes to the invoices before the reads below.
  if is_invoicer_role(role):
    return _page("redirect", href=INVOICER_HOME)

  settings: dict[str, Any] | None = None

  async def is_sandbox() -> bool:
    nonlocal settings
    if settings is None:
      settings = ((await repository.read_dashboard_settings(session, company_id)).first or {}) if company_id else {}
    return settings.get("is_sandbox") is True

  # The inbox workspace's address leads to the new Inkorg page for a company whose inbox is that page: the one rule
  # /inkorg asks too (api.documents.inbox_page), so the two routes never send a request back and forth. For every other
  # company nothing below changes.
  if inbox_page.is_inbox_workspace(sector, slug) and await inbox_page.inbox_is_new_page(inbox_page.company_inbox_reads(session, company_id, is_sandbox)):
    return _page("redirect", href=inbox_page.inkorg_href_from_workspace_query(query))

  definition = get_extension_definition(sector, slug)
  if definition is None:
    return _page("not_found")

  # Sandbox lock first, before the paywall: a demo company holds what every new company gets, so the paywall would wave
  # it through onto a workspace whose external services the sandbox blocks.
  if extension_locked_in_sandbox(sector, slug) and await is_sandbox():
    return _page("sandbox_lock", definition=definition)

  # An extension whose entire value needs a capability is blocked at the page, not just at its API routes. Fail closed:
  # no resolvable company or the capability absent, both block.
  required = required_capability_for_extension(sector, slug)
  if required is not None and not (company_id is not None and await has_capability(session, company_id, required)):
    return _page("paywall", definition=definition)

  return _page("workspace", definition=definition)
