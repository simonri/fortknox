"""Payment order statuses (payment_orders.status), port of src/lib/payments/orders/status.ts.

Provider-neutral: what the company needs to know about a payment it asked its bank to make. Each provider adapter maps its own
status vocabulary onto these; the raw provider status is kept next to it (provider_status).

The database trigger enforce_payment_order_lifecycle() is the authority on which moves are allowed; PAYMENT_ORDER_TRANSITIONS
mirrors it so callers can decide before writing, and a test pins the two lists together.

An order is a mapping of its payment_orders columns; the keys each function reads beside `status` are optional.
"""

from collections.abc import Mapping
from typing import Any, Literal

type PaymentOrderStatus = Literal[
  "draft",
  "approved",
  "submitted",
  "awaiting_signature",
  "awaiting_second_signer",
  "accepted",
  "executed",
  "rejected",
  "cancelled",
  "failed",
]

PAYMENT_ORDER_STATUSES: tuple[PaymentOrderStatus, ...] = (
  "draft",
  "approved",
  "submitted",
  "awaiting_signature",
  "awaiting_second_signer",
  "accepted",
  "executed",
  "rejected",
  "cancelled",
  "failed",
)

# No move leaves these.
FINAL_PAYMENT_ORDER_STATUSES: frozenset[str] = frozenset({"executed", "rejected", "cancelled", "failed"})

# Signed, or being signed: the bank pays it on its date unless it is cancelled there. A second payment of the invoice meanwhile
# pays the supplier twice (findSignedBankPayment). Not here: 'submitted' is unsigned and never executes (the status sync cancels
# it at the bank once its invoice is paid another way), and an executed order is settled by the payment that records it.
SIGNED_PAYMENT_ORDER_STATUSES: tuple[PaymentOrderStatus, ...] = ("awaiting_signature", "awaiting_second_signer", "accepted")

# The statuses of an order whose payment the bank holds, or may hold: unsigned ('submitted': created at the bank, or being
# created) or signed, or being signed. The status sync reads each of them at the bank, and the database leaves them to the bank
# when their invoice closes (cancel_open_payment_orders_for_closed_invoice): it records invoice_closed on them and cancels none.
# A signed one still executes on its date; an unsigned one never does, and the status sync asks the bank to cancel it.
BANK_HELD_PAYMENT_ORDER_STATUSES: tuple[PaymentOrderStatus, ...] = ("submitted", *SIGNED_PAYMENT_ORDER_STATUSES)

# Ended without the bank paying it.
_ENDED_UNPAID_PAYMENT_ORDER_STATUSES = frozenset({"rejected", "cancelled", "failed"})


def counts_as_used_bank_payment(order: Mapping[str, Any]) -> bool:
  """Whether an order that reached the provider counts as a bank payment the company used (the monthly allowance and the usage
  statement). One that ended unpaid before anybody signed it does not: the bank refused it or the BankID never completed, so
  nothing was sent on the company's behalf. A signed one counts whatever became of it afterwards."""
  return bool(order.get("signed_at")) or order["status"] not in _ENDED_UNPAID_PAYMENT_ORDER_STATUSES


PAYMENT_ORDER_TRANSITIONS: dict[PaymentOrderStatus, tuple[PaymentOrderStatus, ...]] = {
  "draft": ("approved", "cancelled"),
  "approved": ("draft", "submitted", "cancelled", "failed"),
  # Back to approved only when the bank holds nothing (the trigger checks it).
  "submitted": ("approved", "awaiting_signature", "awaiting_second_signer", "accepted", "executed", "rejected", "cancelled", "failed"),
  "awaiting_signature": ("submitted", "awaiting_second_signer", "accepted", "executed", "rejected", "cancelled", "failed"),
  "awaiting_second_signer": ("accepted", "executed", "rejected", "cancelled", "failed"),
  "accepted": ("executed", "rejected", "cancelled", "failed"),
  "executed": (),
  "rejected": (),
  "cancelled": (),
  "failed": (),
}


def can_move_payment_order(from_: PaymentOrderStatus, to: PaymentOrderStatus) -> bool:
  return from_ == to or to in PAYMENT_ORDER_TRANSITIONS[from_]


def is_open_payment_order(order: Mapping[str, Any]) -> bool:
  """Whether an order still covers its invoice: the invoice must not be put in another order or a payment file. An executed
  order counts until its debit is matched to the invoice (supplier_invoice_payment_id set): before that the invoice still shows
  as unpaid, and a second payment would pay it twice. Same rule as the partial unique index
  uq_payment_orders_open_per_supplier_invoice."""
  if order["status"] == "executed":
    return not order.get("supplier_invoice_payment_id")
  return order["status"] not in FINAL_PAYMENT_ORDER_STATUSES


# Every status an open order can have, for a plain status read. 'executed' is included because an executed order stays open until
# its debit is matched; is_open_payment_order then drops the matched ones in code.
OPEN_PAYMENT_ORDER_CANDIDATE_STATUSES: tuple[PaymentOrderStatus, ...] = tuple(
  status for status in PAYMENT_ORDER_STATUSES if status == "executed" or status not in FINAL_PAYMENT_ORDER_STATUSES
)

# The statuses of an order that waits for a person and that no bank holds: prepared and not approved, or approved and not signed.
# Nothing is sent, and nothing is paid, until that person acts, and no status sync ever moves one on. They are the orders the
# Betalningar page lists under Att godkänna and Att signera, and where an order lands again when a BankID ends unsigned
# (crm#1470).
UNSIGNED_PAYMENT_ORDER_STATUSES: tuple[PaymentOrderStatus, ...] = ("draft", "approved")

# approval: a person approves it, then it is signed. signature: approved, a person signs it with BankID.
type PaymentOrderWaitsFor = Literal["approval", "signature"]


def payment_order_waits_for(order: Mapping[str, Any]) -> PaymentOrderWaitsFor | None:
  """What an order waits for from a person before the bank gets it; None once it has gone to the bank, and when it is closed. An
  open order covers its invoice whatever it waits for (is_open_payment_order: no second payment), so "is it open" never answered
  "is anyone asked to do something" (crm#1925). One reading for the supplier invoice list's marker and the Att göra row."""
  if order["status"] == "draft":
    return "approval"
  if order["status"] == "approved":
    return "signature"
  return None


# Signing statuses a finalised BankID leaves on its batch (payment_order_batches.status): the person signed, and nothing in that
# signing waits for them any more.
SIGNING_FINISHED_BATCH_STATUSES = frozenset({"signed", "awaiting_second_signer"})

# How long the status sync keeps asking about a BankID the bank still reports open, or cannot read: far past any BankID's own
# life. Past it the orders go back to 'submitted', as every unfinished signing did before crm#1470, and nothing is cancelled,
# since the bank never said the BankID failed. A skattekonto payment unsigned this long no longer counts as on its way.
UNANSWERED_SIGNING_MINUTES = 60

# A signed payment the bank will pay on a later day (accepted, its execution date more than SCHEDULED_PAYMENT_AHEAD_DAYS away) is
# asked about this often, not on every status run: nothing happens to it at the bank before its day unless someone cancels it
# there. Every other payment at the bank is asked about on every run. Well inside the day after which a row says the bank has
# stopped answering: a planned payment never reads as silent between two reads.
SCHEDULED_PAYMENT_READ_EVERY_MS = 6 * 60 * 60_000
SCHEDULED_PAYMENT_AHEAD_DAYS = 1


def is_signable_again(order: Mapping[str, Any], batch_status: str | None) -> bool:
  """The order's payment waits at the bank unsigned in a signing nobody is in ('created'): its BankID never started (the bank
  refused the start), or it ended before its payments were cancelled at the bank (as every BankID that ended unsigned did until
  crm#1470; now they are cancelled and the signing fails), or the bank never said how its BankID ended (the status sync,
  UNANSWERED_SIGNING_MINUTES). Signing it again restarts that signing, which reads each payment at the bank first; a stopped
  signing ('failed') is not offered again."""
  return (
    order["status"] == "submitted"
    and bool(order.get("provider_payment_id"))
    and not order.get("outcome_unknown_at")
    and bool(order.get("batch_id"))
    and batch_status == "created"
  )


def is_bank_confirming(order: Mapping[str, Any], batch_status: str | None) -> bool:
  """The bank is confirming the payment: its BankID finalised (the batch is signed) while the bank still answers that it has only
  received it (RCVD), so the order stays awaiting_signature (a 'submitted' answer never moves an order on). Nothing is left to
  sign. A bank may confirm one payment of a basket minutes after the rest (crm desk #1267, Handelsbanken); the signing poll
  follows it for a while, then the status sync. Shown as such, not as waiting for a signature."""
  return order["status"] == "awaiting_signature" and not order.get("outcome_unknown_at") and batch_status in SIGNING_FINISHED_BATCH_STATUSES
