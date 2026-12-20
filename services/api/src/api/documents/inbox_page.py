"""Which page is a company's inbox: the new page (/inkorg) or the workspace of the invoice-inbox extension
(/e/general/invoice-inbox). Port of src/lib/inkorg/inbox-page.ts (documents.api.06).

One rule, asked by both routes on the server. The new page's route renders when the answer is the new page and sends
the request to the workspace otherwise; the workspace's route sends the request to the new page when the answer is
the new page and renders otherwise. The answer does not depend on which address was asked for, so a request is
redirected at most once: the route it arrives at gets the same answer and renders.

In Accounted both routes were Next server pages; in Fortknox the rule stays on the server (the rollout list and the
capability are server reads) and the web routes ask it.
"""

import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.storage_proxy import search_params_to_string
from api.bookkeeping.to_book import TO_BOOK_RETURN_PARAM
from api.companies.capabilities import has_capability
from api.companies.entitlement_keys import extension_locked_in_sandbox, required_capability_for_extension
from api.documents.inkorg_flag import INKORG_FOCUS_QUERY, INKORG_HREF, INKORG_VIEW_QUERY, is_inkorg_v2_enabled
from api.integrations.sectors import get_extension_definition

# The extension both pages belong to, as the workspace's address names it.
INBOX_EXTENSION_SECTOR = "general"
INBOX_EXTENSION_SLUG = "invoice-inbox"

# Why a company's inbox is the workspace and not the new page:
#   outside_rollout: no company, or a company outside INKORG_V2_COMPANY_IDS;
#   no_extension: the installation has no invoice-inbox extension, neither page exists;
#   sandbox_lock: a sandbox company, where the extension is locked in the sandbox (the workspace shows its lock);
#   no_capability: the company does not hold the capability the extension needs (the workspace shows the paywall).
type NotNewInboxReason = Literal["outside_rollout", "no_extension", "sandbox_lock", "no_capability"]

type _Read = Callable[[], bool | Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class InboxPageReads:
  """What the rule reads. The two functions are asked only when everything before them holds."""

  # The company is in the new page's rollout (is_inkorg_v2_enabled); never true without a company.
  in_rollout: bool
  # The installation has the invoice-inbox extension.
  extension_exists: bool
  # The workspace would show its sandbox lock: the extension is locked in the sandbox and the company is a sandbox.
  sandbox_locked: _Read
  # The company holds the capability the extension needs; true when it needs none.
  has_capability: _Read


async def _ask(read: _Read) -> bool:
  value = read()
  return await value if inspect.isawaitable(value) else value


async def why_not_new_inbox(reads: InboxPageReads) -> NotNewInboxReason | None:
  """Why the company's inbox is not the new page, or None when it is. The checks run in the order the new page's route
  makes them, and a later one is read only when the ones before it passed: a company outside the rollout costs no
  read."""
  if not reads.in_rollout:
    return "outside_rollout"
  if not reads.extension_exists:
    return "no_extension"
  if await _ask(reads.sandbox_locked):
    return "sandbox_lock"
  if not await _ask(reads.has_capability):
    return "no_capability"
  return None


async def inbox_is_new_page(reads: InboxPageReads) -> bool:
  """This company's inbox is the new page."""
  return await why_not_new_inbox(reads) is None


def company_inbox_reads(session: AsyncSession, company_id: UUID | str | None, is_sandbox: Callable[[], Awaitable[bool]]) -> InboxPageReads:
  """The rule's reads for one company, the same for both routes. `is_sandbox` is the caller's read of the company's
  settings row, which the dashboard makes once per request."""
  required = required_capability_for_extension(INBOX_EXTENSION_SECTOR, INBOX_EXTENSION_SLUG)

  async def sandbox_locked() -> bool:
    return extension_locked_in_sandbox(INBOX_EXTENSION_SECTOR, INBOX_EXTENSION_SLUG) and await is_sandbox()

  async def holds_capability() -> bool:
    # An extension that needs no capability has no paywall.
    if required is None:
      return True
    return bool(company_id) and await has_capability(session, str(company_id), required)

  return InboxPageReads(
    in_rollout=is_inkorg_v2_enabled(str(company_id) if company_id else None),
    extension_exists=get_extension_definition(INBOX_EXTENSION_SECTOR, INBOX_EXTENSION_SLUG) is not None,
    sandbox_locked=sandbox_locked,
    has_capability=holds_capability,
  )


def is_inbox_workspace(sector: str, slug: str) -> bool:
  """Whether an extension workspace's address is the inbox workspace's."""
  return sector == INBOX_EXTENSION_SECTOR and slug == INBOX_EXTENSION_SLUG


# A page's query as the router hands it over: a repeated parameter is a list.
type RouteQuery = Mapping[str, str | Sequence[str] | None]


def inkorg_href_from_workspace_query(query: RouteQuery) -> str:
  """The new page's address for a request that asked for the workspace's.

  The workspace reads nothing from its address: it opens a document from its own list, never from a parameter, so
  there is no parameter of its own to turn into the new page's focus. What the new page reads is kept: the view, the
  document to open (`fokus`) and, with a document, the list to return to. A repeated parameter keeps its first value.
  Everything else is dropped."""

  def first(name: str) -> str | None:
    value: Any = query.get(name)
    if value is not None and not isinstance(value, str):
      value = value[0] if len(value) > 0 else None
    return value or None

  kept: list[tuple[str, str]] = []
  view = first(INKORG_VIEW_QUERY)
  if view:
    kept.append((INKORG_VIEW_QUERY, view))
  focus = first(INKORG_FOCUS_QUERY)
  if focus:
    kept.append((INKORG_FOCUS_QUERY, focus))
    # The new page reads the way back only beside a document to open.
    back = first(TO_BOOK_RETURN_PARAM)
    if back:
      kept.append((TO_BOOK_RETURN_PARAM, back))
  search = search_params_to_string(kept)
  return f"{INKORG_HREF}?{search}" if search else INKORG_HREF
