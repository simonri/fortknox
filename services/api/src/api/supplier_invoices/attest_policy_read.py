"""Supplier invoices' one attest rule, read for the payment side (src/lib/supplier-invoices/attest-policy-read.ts).

Stubs (PLAN 4.10), needed by platform.api.09 (api.common.composition.payment_attest_gate); purchasing.api.09 ports them.
"""

from collections.abc import Sequence
from typing import Any

from api.common.port_stub import PortStub


async def load_attest_blocked_invoice_ids(session: Any, company_id: Any, invoice_ids: Sequence[str]) -> set[str]:
  """The invoices among `invoice_ids` the attest policy keeps from being paid."""
  raise PortStub("src/lib/supplier-invoices/attest-policy-read.ts:loadAttestBlockedInvoiceIds")


async def load_company_attests_supplier_invoices(session: Any, company_id: Any) -> bool:
  """Whether the company attests supplier invoices at all."""
  raise PortStub("src/lib/supplier-invoices/attest-policy-read.ts:loadCompanyAttestsSupplierInvoices")
