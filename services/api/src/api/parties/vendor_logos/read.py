"""The stored icon for each counterpart of a list, in one query (port of src/lib/vendor-logos/read.ts).

Each counterpart's domain is resolved here (resolve.py, pure), and the domains with a found icon are read from
vendor_logos. What leaves is a public URL into our own logos bucket, named by content hash: the browser never learns the
domain and never contacts the vendor. A failed read is no logo, never a failed list.
"""

from collections.abc import Sequence
from typing import NotRequired, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.companies import public_files
from api.parties.vendor_logos.repository import VendorLogoRepository
from api.parties.vendor_logos.resolve import resolve_vendor_domain
from api.parties.vendor_logos.schedule import LOGO_BUCKET

# Domains per query.
IN_CHUNK = 300


class CounterpartRef(TypedDict):
  key: str
  """The caller's key for the row (an item id, a transaction id)."""
  name: str | None
  texts: NotRequired[Sequence[str | None]]
  emails: NotRequired[Sequence[str | None]]


async def vendor_logo_urls(counterparts: Sequence[CounterpartRef], *, session: AsyncSession) -> dict[str, str]:
  """key -> public icon URL, for the counterparts that have one. Rows without a resolvable domain, or whose domain has no
  found icon, are absent."""
  domain_of: dict[str, str] = {}
  for c in counterparts:
    if resolved := resolve_vendor_domain(c["name"], texts=c.get("texts", ()), emails=c.get("emails", ())):
      domain_of[c["key"]] = resolved.domain
  domains = list(dict.fromkeys(domain_of.values()))
  path_of: dict[str, str] = {}
  try:
    for i in range(0, len(domains), IN_CHUNK):
      # A savepoint, so a failed read leaves the caller's transaction usable.
      async with session.begin_nested():
        path_of |= await VendorLogoRepository(session).found_paths(domains[i : i + IN_CHUNK])
  except Exception:
    # No logo is a fine answer; the list itself must not fail over one.
    return {}
  return {key: public_files.public_url(LOGO_BUCKET, path_of[domain]) for key, domain in domain_of.items() if domain in path_of}
