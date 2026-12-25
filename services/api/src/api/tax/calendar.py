"""The tax calendar's helpers (port of src/lib/calendar/utils.ts, what the API reads of it). parseDate, formatDateISO and
startOfDay are date.fromisoformat and isoformat here, isInvoiceOverdue is api.invoices' own rule, and the Swedish labels
belong to the calendar page (apps/web)."""

from collections.abc import Mapping
from typing import Any

from api.common.dates import is_past_due, today_iso_stockholm
from api.deadlines.open import is_open_deadline


def is_deadline_overdue(deadline: Mapping[str, Any]) -> bool:
  """An open deadline past its due date on the Swedish day."""
  return is_open_deadline(deadline) and is_past_due(deadline["due_date"], today_iso_stockholm())
