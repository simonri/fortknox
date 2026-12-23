"""An invoice registered from the books (port of src/lib/bookkeeping/registered-from-books.ts): issued in another system and
held here as a header linked to the verifikat that booked it (invoices.journal_entry_id), written without lines
(gnubok_register_booked_invoice, crm#1094). An invoice issued here has lines; one the provider migration linked but could
not give lines reads the same way. No provenance column is needed: the state itself is the marker.

For such a row the invoice is the original document, kept as underlag on that verifikat. Our own render of it is a header
with totals, so every surface that shows "the invoice" reads this one predicate and points to the verifikat instead of
presenting the render as the invoice (crm#1131). The register's coverage boundary applies the same predicate in SQL
(get_invoice_register_coverage): a registration is one open item of an older history.
"""

from collections.abc import Mapping, Sequence
from typing import Any


def is_registered_from_books(invoice: Mapping[str, Any], lines: Sequence[Any] | None) -> bool:
  """isRegisteredFromBooks: True for an invoice registered from the books. `lines` are the invoice's rows as the caller read
  them; None gets False: a row that did not report its lines is not judged. A kreditfaktura of a registration
  (credited_invoice_id) is issued and booked here without lines, so it is not one; a row that does not report that
  column is judged on its link and lines."""
  return invoice.get("journal_entry_id") is not None and not invoice.get("credited_invoice_id") and lines is not None and len(lines) == 0
