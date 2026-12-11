"""A customer invoice's verifikat, reversed (src/lib/invoices/invoice-verifikat-reversal.ts).

Stub (PLAN 4.10), needed by platform.api.09 (api.common.composition.reversal_hooks); invoicing.api.24 ports it.
"""

from typing import Any

from api.common.port_stub import PortStub


async def assert_invoice_verifikat_reversible(session: Any, company_id: Any, journal_entry_id: str) -> None:
  raise PortStub("src/lib/invoices/invoice-verifikat-reversal.ts:assertInvoiceVerifikatReversible")
