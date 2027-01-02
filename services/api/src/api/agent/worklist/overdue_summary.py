"""The overdue customer invoices' facts as one figure (port of src/lib/worklist/overdue-summary.ts): the Att göra row and the MCP attention
resource read the same count and amount."""

from collections.abc import Mapping, Sequence
from typing import Any

from api.agent.worklist.types import OverdueInvoicesDue
from api.currency.currency_utils import is_ledger_currency
from api.invoices.overdue import invoice_days_overdue
from api.money import sum_ore, to_double


def summarize_overdue_invoices(rows: Sequence[Mapping[str, Any]], today: str | None = None) -> OverdueInvoicesDue | None:
  """summarizeOverdueInvoices: None for no rows. A SEK invoice adds its remaining_amount; one in another currency the
  same share of its stored total_sek (the rate it was booked at), or, without one, is counted in unconverted_count instead of mixing
  currencies into the sum."""
  if not rows:
    return None
  # Doubles until sum_ore rounds, as the TS computed the share: the web's copy reads the same figure.
  amounts: list[float] = []
  unconverted = 0
  for row in rows:
    remaining = to_double(next((amount for amount in (row["remaining_amount"], row["total"]) if amount is not None), 0))
    total = to_double(row["total"] or 0)
    if is_ledger_currency(row["currency"]):
      amounts.append(remaining)
    elif row["total_sek"] is None or total == 0:
      unconverted += 1
    else:
      amounts.append(to_double(row["total_sek"]) * remaining / total)
  oldest = min(row["due_date"] for row in rows)
  return {
    "count": len(rows),
    "remaining_sek": sum_ore(amounts),
    "unconverted_count": unconverted,
    "oldest_due_date": oldest,
    "oldest_days_overdue": invoice_days_overdue(oldest, today),
  }
