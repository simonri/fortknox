"""A supplier invoice's registration verifikat, reversed (src/lib/supplier-invoices/registration-reversal.ts).

Stubs (PLAN 4.10), needed by platform.api.09 (api.common.composition.reversal_hooks); purchasing.api.10 ports them.
"""

from typing import Any

from api.common.port_stub import PortStub


async def assert_supplier_invoice_registration_reversible(session: Any, company_id: Any, journal_entry_id: str) -> None:
  raise PortStub("src/lib/supplier-invoices/registration-reversal.ts:assertSupplierInvoiceRegistrationReversible")


async def release_supplier_invoice_registration_after_reversal(session: Any, company_id: Any, journal_entry_id: str) -> None:
  raise PortStub("src/lib/supplier-invoices/registration-reversal.ts:releaseSupplierInvoiceRegistrationAfterReversal")
