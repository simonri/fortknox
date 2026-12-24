"""An invoice's collection case, its handover checklist and its escalation check (src/lib/collections/invoice-collection.ts,
invoicing.api.18).

Stubs (PLAN 4.10), needed by the invoice collection routes (invoicing.api.15). Answers and rows are mappings with the TypeScript's keys.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def load_invoice_case(session: AsyncSession, company_id: Any, invoice_id: str, *, refresh: bool, log: Any = None) -> dict[str, Any] | None:
  """loadInvoiceCase: the open case, or the latest closed or refused one, read again from the provider at most once a minute
  with `refresh`; None when the invoice has none."""
  raise PortStub("src/lib/collections/invoice-collection.ts:loadInvoiceCase")


async def load_invoice_readiness(
  session: AsyncSession, company_id: Any, invoice_id: str, dismissed_transaction_ids: list[str], *, user_id: Any, log: Any = None
) -> dict[str, Any] | None:
  """loadInvoiceReadiness: the handover's checklist, claim and bank check; None without a connection or an invoice."""
  raise PortStub("src/lib/collections/invoice-collection.ts:loadInvoiceReadiness")


async def load_case_escalation_check(
  session: AsyncSession, company_id: Any, invoice_id: str, dismissed_transaction_ids: list[str], *, log: Any = None
) -> dict[str, Any] | None:
  """loadCaseEscalationCheck: still owed, every payment reported, and the bank, for an open case waiting for a decision."""
  raise PortStub("src/lib/collections/invoice-collection.ts:loadCaseEscalationCheck")
