"""BOLAGET_COMPANY_IDS, the Bolaget rollout for commitments and holdings (src/lib/env/commitments-switch.ts, platform.api.10).

The capabilities loader (api.companies.modules.capabilities) reads whether the Avtal och åtaganden part of year-end is
on for a company through this module; the port is api.common.switches.commitments_switch.
"""

from api.common.switches.commitments_switch import commitments_enabled_for

__all__ = ["commitments_enabled_for"]
