"""What the reminder policy reads about an invoice (src/lib/reminders/facts.ts, invoicing.api.27).

Only the error the reminders routes (invoicing.api.15) answer 404 for; the facts themselves are not ported yet.
"""


class ReminderInvoiceNotFoundError(Exception):
  """The invoice is not one of the company's."""

  def __init__(self) -> None:
    super().__init__("Invoice not found")
