"""BOLAGET_COMPANY_IDS, the Bolaget rollout for commitments and holdings (src/lib/env/commitments-switch.ts, platform.api.10).

Stub (PLAN 4.10) for tenancy.api.06: the capabilities loader (api.companies.modules.capabilities) reads whether the
Avtal och åtaganden part of year-end is on for a company. Platform replaces this file when it ports the switch.
"""

from api.common.port_stub import PortStub


def commitments_enabled_for(company_id: str | None) -> bool:
  """Whether commitments and holdings are switched on for this company: BOLAGET_COMPANY_IDS lists it, or is `*`."""
  raise PortStub("src/lib/env/commitments-switch.ts:commitmentsEnabledFor")
