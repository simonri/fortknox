"""The bank check before a claim goes to collections (src/lib/collections/bank-check.ts).

Stub (PLAN 4.10), needed by banking.tests.04 (tests/banking/test_pg_bank_row_open_read.py asks every door whether a bank
row is open work); invoicing.api.16 ports the module.
"""

from typing import Any
from uuid import UUID

from api.common.port_stub import PortStub


async def load_unexplained_inbound_rows(session: Any, company_id: UUID, *, invoice_date: str, today: str) -> list[dict[str, Any]]:
  """The company's open inbound bank rows (open_bank_rows: amount above 0, no invoice or supplier invoice link) dated from
  the invoice's day to today, by id: id, date, amount, description, original_description, merchant_name, reference and
  potential_invoice_id. No row cap."""
  raise PortStub("src/lib/collections/bank-check.ts:loadUnexplainedInboundRows")
