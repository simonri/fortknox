"""src/lib/invoices/payment-date.ts (ported early by invoicing.delta.02): a payment recorded by hand is dated the day the
money moved, so never ahead of today in Sweden (BFL 5 kap 2 §). A bank row's date is the bank's fact and is not judged."""

from typing import Any

from api.common.dates import today_iso_stockholm


def future_payment_date_refusal(payment_date: str, today: str | None = None) -> dict[str, Any] | None:
  """futurePaymentDateRefusal: {code, details} for a date ahead of today, else None."""
  today = today or today_iso_stockholm()
  if payment_date <= today:
    return None
  return {"code": "PAYMENT_DATE_IN_FUTURE", "details": {"field": "payment_date", "attempted": payment_date, "today": today}}
