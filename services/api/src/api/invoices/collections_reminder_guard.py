"""Port of src/lib/collections/reminder-guard.ts: Fortknox's own reminders never run beside the collections provider's (the provider
runs the whole ladder). A reminder sender must skip an invoice with an open case, and every invoice of a company whose collections
connection is active, so it can never send a reminder, or book a reminder fee, on an invoice the provider is pursuing or is about to be
given. Accounted removed its old dormant sender; this guard stays for whichever sender comes next.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.invoices.collections_rows import read_rows


@dataclass(frozen=True, slots=True)
class ReminderExclusions:
  # Companies with an active collections connection.
  companies: frozenset[str] = frozenset()
  # Invoices with an open collection case.
  invoices: frozenset[str] = frozenset()


async def load_reminder_exclusions(session: AsyncSession, candidates: Iterable[Mapping[str, Any]]) -> ReminderExclusions:
  """The exclusions for the candidates ({id, company_id}). Fails closed: a read that fails raises, so nobody gets a reminder this run.
  Open cases are read per company, not per invoice: the run can hold a thousand invoices, far fewer companies."""
  companies = list({str(c["company_id"]) for c in candidates})
  if not companies:
    return ReminderExclusions()
  connections = await read_rows(
    session, "SELECT company_id FROM collection_connections WHERE company_id = ANY(CAST(:c AS uuid[])) AND state = 'active'", c=companies
  )
  cases = await read_rows(session, "SELECT invoice_id FROM collection_cases WHERE company_id = ANY(CAST(:c AS uuid[])) AND is_open", c=companies)
  return ReminderExclusions(frozenset(r["company_id"] for r in connections), frozenset(r["invoice_id"] for r in cases))


def is_reminder_excluded(exclusions: ReminderExclusions, invoice: Mapping[str, Any]) -> bool:
  return str(invoice["company_id"]) in exclusions.companies or str(invoice["id"]) in exclusions.invoices
