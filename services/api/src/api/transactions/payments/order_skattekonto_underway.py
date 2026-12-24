"""What the company's bank payments to the skattekonto (payment_orders with purpose 'skattekonto') already cover and the synced saldo
cannot show yet (port of src/lib/payments/orders/skattekonto-underway.ts). Hem's Betala row and the payment dialog read it here, the
Skattekonto page's own shortfall line in the browser, and the two must never disagree.
"""

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from api.money import sum_ore
from api.transactions.payments.order_status import SIGNING_FINISHED_BATCH_STATUSES, UNANSWERED_SIGNING_MINUTES, PaymentOrderStatus

SKATTEKONTO_PAYMENT_UNDERWAY_STATUSES: tuple[PaymentOrderStatus, ...] = (
  "approved",
  "submitted",
  "awaiting_signature",
  "awaiting_second_signer",
  "accepted",
)
"""A skattekonto payment through the bank that a person approved and the bank has not finished: from approved to accepted."""

SKATTEKONTO_PAYMENT_COVER_STATUSES: tuple[PaymentOrderStatus, ...] = (*SKATTEKONTO_PAYMENT_UNDERWAY_STATUSES, "executed")
"""The statuses to read: the ones on their way, and executed (counted only after the saldo was fetched)."""


def is_skattekonto_payment_underway(order: Mapping[str, Any], now: datetime) -> bool:
  """isSkattekontoPaymentUnderway over an order's `status` and `signing` ({status, signing_started_at} of the batch it is in, None for
  an order in none): whether it is on its way to the bank, so it covers its amount.

  A payment waiting for its BankID (awaiting_signature) is on its way only while that signing can still finish: for
  UNANSWERED_SIGNING_MINUTES after it started, where the status sync stops waiting for the BankID too. Past it, a payment nobody signed
  would hide a real shortfall on the skattekonto for as long as the bank cannot be read (crm#1721). The window runs from the signing's
  start, so a failed status read never extends it, and nothing is cancelled here: the order stays as it is, and Hem and the Skattekonto
  page ask for the money again. A signing whose BankID finished (the bank is still confirming it) counts at any age, as does every
  status a read moves the order on to."""
  if order["status"] not in SKATTEKONTO_PAYMENT_UNDERWAY_STATUSES:
    return False
  if order["status"] != "awaiting_signature":
    return True
  signing = order["signing"]
  if not signing:
    return False
  if signing["status"] in SIGNING_FINISHED_BATCH_STATUSES:
    return True
  started = signing["signing_started_at"]
  return started is not None and now - started < timedelta(minutes=UNANSWERED_SIGNING_MINUTES)


def skattekonto_payments_covering(orders: Iterable[Mapping[str, Any]], fetched_at: datetime | None, now: datetime) -> Decimal:
  """skattekontoPaymentsCovering: every order on its way to the bank (approved up to accepted, a signing nobody finished only while it
  can) covers its amount, and so does every one the bank executed after the saldo was fetched. A draft nobody approved pays nothing.
  Without a snapshot (`fetched_at` None) only the orders on their way count, since nothing tells whether an executed one already reached
  the charge the company reads."""

  def covers(order: Mapping[str, Any]) -> bool:
    if is_skattekonto_payment_underway(order, now):
      return True
    executed = order["executed_at"]
    return order["status"] == "executed" and fetched_at is not None and executed is not None and executed > fetched_at

  return sum_ore(order["amount"] for order in orders if covers(order))
