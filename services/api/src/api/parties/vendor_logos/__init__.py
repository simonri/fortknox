"""The vendors' own icons (src/lib/vendor-logos, parties)."""

from collections.abc import Sequence
from typing import Any

from api.common.port_stub import PortStub


async def vendor_logo_urls(refs: Sequence[dict[str, Any]]) -> dict[str, str]:
  """src/lib/vendor-logos/read.ts vendorLogoUrls: the stored icon URL per counterpart key (`{key, name, ...hints}`
  each); a counterpart with none stored is absent. Stub (PLAN 4.10), needed by documents.api.04 (GET
  /inkorg/expectations)."""
  raise PortStub("src/lib/vendor-logos/read.ts:vendorLogoUrls")
