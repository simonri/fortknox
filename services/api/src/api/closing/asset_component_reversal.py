"""A K3 component replacement or a nedskrivning, reversed (src/lib/bokslut/assets/component-reversal.ts).

Stubs (PLAN 4.10), needed by platform.api.09 (api.common.composition.reversal_hooks); closing.api.11 ports them.
"""

from typing import Any

from api.common.port_stub import PortStub


async def assert_component_replacement_reversible(session: Any, company_id: Any, journal_entry_id: str) -> None:
  raise PortStub("src/lib/bokslut/assets/component-reversal.ts:assertComponentReplacementReversible")


async def assert_value_adjustment_reversible(session: Any, company_id: Any, journal_entry_id: str) -> None:
  raise PortStub("src/lib/bokslut/assets/component-reversal.ts:assertValueAdjustmentReversible")


async def release_components_after_reversal(session: Any, company_id: Any, journal_entry_id: str) -> None:
  raise PortStub("src/lib/bokslut/assets/component-reversal.ts:releaseComponentsAfterReversal")
