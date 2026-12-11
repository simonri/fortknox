"""An expense claim's verifikat, reversed on its own (src/lib/expenses/claim-verifikat-reversal.ts).

Stub (PLAN 4.10), needed by platform.api.09 (api.common.composition.reversal_hooks); purchasing.api.07 ports it.
"""

from typing import Any

from api.common.port_stub import PortStub


async def assert_expense_claim_verifikat_reversible(session: Any, company_id: Any, journal_entry_id: str) -> None:
  raise PortStub("src/lib/expenses/claim-verifikat-reversal.ts:assertExpenseClaimVerifikatReversible")
