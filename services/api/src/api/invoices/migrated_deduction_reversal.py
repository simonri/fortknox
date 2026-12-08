"""A migrated invoice's deduction reclassification, reversed (src/lib/invoices/migrated-deduction-reversal.ts).

Stubs (PLAN 4.10), needed by platform.api.09 (api.common.composition.reversal_hooks); invoicing.api.25 ports them.
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


async def assert_migrated_deduction_reversible(session: Any, company_id: Any, entry: Mapping[str, Any]) -> None:
  raise PortStub("src/lib/invoices/migrated-deduction-reversal.ts:assertMigratedDeductionReversible")


async def sync_migrated_deduction_after_reversal(session: Any, company_id: Any, entry: Mapping[str, Any]) -> None:
  raise PortStub("src/lib/invoices/migrated-deduction-reversal.ts:syncMigratedDeductionAfterReversal")
