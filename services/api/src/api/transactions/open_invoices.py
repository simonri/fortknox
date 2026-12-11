"""The bank side's plug-in point for the open customer invoices (src/lib/transactions/open-invoices.ts).

Typed stub (RULINGS 1), copied by platform.api.09 because api.common.composition.open_invoices answers it before
banking.api.19 ports the contract file; that chunk fills this module and closes the stubs row.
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
