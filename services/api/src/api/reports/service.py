"""Report services. Stubs for the parts other modules need before reports is ported (PLAN 4.10)."""

from typing import Any

from api.common.port_stub import PortStub


async def record_app_release(raw_version: str | None) -> str | None:
  """Record the running version in app_releases (BFNAR 2013:2 p. 9.16) if this process has not already. Never
  raises once ported; returns the 12-character version, None when unknown."""
  raise PortStub("src/lib/reports/app-releases.ts:recordAppRelease")


def sru_amount(amount: Any) -> str:
  """An SRU amount field: whole kronor, öre truncated (truncateToWholeKronor), as a string."""
  raise PortStub("src/lib/reports/sru/format.ts:sruAmount")
