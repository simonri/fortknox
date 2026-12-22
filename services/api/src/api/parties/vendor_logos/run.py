"""One run of the vendor-logo cron (src/lib/vendor-logos/run.ts). Stub (PLAN 4.10): parties.api.05 ports it."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def run_vendor_logos(session: AsyncSession, *, collect: bool) -> dict[str, Any]:
  """runVendorLogos: with `collect`, queue the domains the last year's vendors name; then fetch the ones that are due, a
  few at a time. Answers the RunSummary's counts under their TS keys (`read` holds the collect counts or None)."""
  raise PortStub("src/lib/vendor-logos/run.ts:runVendorLogos")
