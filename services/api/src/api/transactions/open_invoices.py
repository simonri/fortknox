"""The bank side's plug-in point for the open customer invoices (port of src/lib/transactions/open-invoices.ts). The
invoice blocks answer in api.invoices.bank_open_invoices; the static wiring is api.common.composition.open_invoices.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class OpenInvoices:
  load_customer_invoice_pool: Callable[..., Awaitable[Any]]
  """load_customer_invoice_pool(session, company_id) -> the InvoiceMatchPool."""
  suggest_split_parts: Callable[[Any], list[Any]]
  """suggest_split_parts(input) -> a PartSuggestion per part."""
  find_categorize_interception: Callable[..., Awaitable[Any]]
  """find_categorize_interception(session, company_id, input, log) -> the refusal that intercepts a categorize, or None."""
