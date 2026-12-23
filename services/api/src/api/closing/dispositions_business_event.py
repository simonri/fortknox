"""The business event of a bokslutsdisposition (port of src/lib/bokslut/dispositions-business-event.ts, ahead of
closing.api.11, which owns it).
"""

from decimal import Decimal
from typing import Any

from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.year_end_business_events import posting_evidence


def year_end_disposition_business_event(
  *, disposition: str, fiscal_period_id: str, period_end: str, amount: Decimal, link_basis: LinkBasisColumns
) -> dict[str, Any]:
  """yearEndDispositionBusinessEvent: a disposition posted from the year-end wizard (kind year_end.closing, the kind its
  source type year_end names), for the posting port. The category says which act it was: the periodiseringsfond, the
  överavskrivningar and the bolagsskatt file under se.closing.appropriations (BAS 88xx and 89xx), the särskild löneskatt
  on pension costs under expense.personnel. The subject is the fiscal period closed, dated its last day; the amount is
  the proposal's, a SEK magnitude. No party."""
  magnitude = abs(amount)
  return {
    "kind": "year_end.closing",
    "category": "expense.personnel" if disposition == "sarskild_loneskatt" else "se.closing.appropriations",
    "occurredOn": period_end,
    "subject": {"type": "fiscal_period", "id": fiscal_period_id},
    "currency": "SEK",
    "amount": magnitude,
    "amountSek": magnitude,
    **posting_evidence(link_basis),
    "mappingVersion": mapping_version("yearEndDispositions"),
    "jurisdiction": "SE",
  }
