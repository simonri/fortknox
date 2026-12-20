"""Where a purchase's invoice waits: the company's own portal, else the directory's (src/lib/receipt-hunt/company-portals.ts,
purchasing.api.08).

Stubs (PLAN 4.10): purchasing.api.08 ports the file; documents.api.06 needs resolve_portal for the Inkorg's
expectations (api.documents.expectations: findPatterns keeps a bank series with no document only when a portal is
known, expectationsFrom names the portal door). CompanyPortal and ResolvedPortal are the TS shapes, as owner values
(RULINGS 1). documents.api.07 needs portal_key_for and normalize_portal_url, with MAX_PORTAL_VENDOR_LENGTH as an owner
value, for the company's own portals (api.documents.portal_service).
"""

from collections.abc import Sequence
from typing import Literal, TypedDict

from api.common.port_stub import PortStub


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


def resolve_portal(company_portals: Sequence[CompanyPortal], descriptor: str | None) -> ResolvedPortal | None:
  """resolvePortal: the company's own portal whose key the folded descriptor holds (the longest key wins), else the
  directory's entry (portal_directory.lookup_portal); None for a descriptor no invoice is fetched for."""
  raise PortStub("src/lib/receipt-hunt/company-portals.ts:resolvePortal")


# The longest supplier name a portal carries: the `?view=portal:` value takes no more (lib/inkorg/items.ts).
MAX_PORTAL_VENDOR_LENGTH = 80


class PortalUrlOk(TypedDict):
  ok: Literal[True]
  url: str


class PortalUrlRefused(TypedDict):
  ok: Literal[False]


type PortalUrlResult = PortalUrlOk | PortalUrlRefused


def portal_key_for(descriptor: str | None) -> str | None:
  """portalKeyFor: the counterparty key of a bank descriptor, what a company portal is stored under and matched by;
  None when the fold leaves too little to name anyone."""
  raise PortStub("src/lib/receipt-hunt/company-portals.ts:portalKeyFor")


def normalize_portal_url(value: str | None) -> PortalUrlResult:
  """normalizePortalUrl: the link to store from what a person pasted (https only, no credentials, a dotted host, the
  query dropped), or a refusal."""
  raise PortStub("src/lib/receipt-hunt/company-portals.ts:normalizePortalUrl")
