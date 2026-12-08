"""The invoicing block's warning on a posting an open invoice already covers
(src/lib/invoices/voucher-open-invoice-warning.ts).

Stub (PLAN 4.10), needed by platform.api.09 (api.common.composition.voucher_block_warnings); invoicing.api.27 ports it.
"""

from typing import Any

from api.common.port_stub import PortStub


async def open_invoice_voucher_warning(session: Any, company_id: Any, input: Any) -> Any:  # noqa: A002 (the TS name)
  raise PortStub("src/lib/invoices/voucher-open-invoice-warning.ts:openInvoiceVoucherWarning")
