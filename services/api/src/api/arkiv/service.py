"""Arkiv services. Stubs for the parts other modules need before arkiv is ported (PLAN 4.10)."""

from api.common.port_stub import PortStub


def is_arkiv_section_enabled(company_id: str | None) -> bool:
  """src/lib/arkiv/flag.ts isArkivSectionEnabled: the Arkiv sidebar section rollout. ARKIV_COMPANY_IDS '*' is on for
  every company, a comma-separated list for those companies; unset (or no company) is off."""
  raise PortStub("src/lib/arkiv/flag.ts:isArkivSectionEnabled")
