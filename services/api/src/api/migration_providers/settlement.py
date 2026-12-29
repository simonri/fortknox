"""What a provider's payment fields say about an invoice (port of src/lib/providers/settlement.ts, ported early by
import_export.api.02): the one reading of paid, part paid and open on either register, shared by the import and the repair
pass that refreshes payment state afterwards, so a repair never contradicts the import it repairs."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, Literal

from api.money import round_ore, to_double

_ZERO: Final = Decimal(0)


@dataclass(frozen=True, slots=True)
class InvoiceSettlement:
  status: Literal["paid", "partially_paid"] | None
  """The status the payment state implies, or None when the row keeps its lifecycle status."""
  paid_amount: Decimal
  remaining_amount: Decimal
  paid_at: str | None
  """The day the provider says the invoice was paid in full. Never derived from the invoice date: an unknown date stays
  unknown, and a part payment has none."""


NOTHING_SETTLED: Final = InvoiceSettlement(status=None, paid_amount=_ZERO, remaining_amount=_ZERO, paid_at=None)
"""Nothing collected, nothing owed: a kreditfaktura, a voided document."""


def _trusted_balance(payment_status: Mapping[str, Any], total: Decimal) -> Decimal:
  """An explicit payment-status enum saying "not settled" beats a non-positive balance beside it, which is then a
  payload artefact. Without an enum the balance is drift-tolerant: a residual öre resolves to paid."""
  balance = round_ore(payment_status["balance"]["value"])
  if payment_status.get("source") == "enum" and not payment_status.get("paid") and balance <= 0:
    return total
  return balance


def resolve_invoice_settlement(payment_status: Mapping[str, Any], lifecycle_status: str, total: Decimal) -> InvoiceSettlement:
  """resolveInvoiceSettlement. A voided document neither collected nor owes anything; an original the source credited
  stays credited. Otherwise the paid flag and the lifecycle status win over the amounts, and a balance declares a
  settlement on its own only when there is an amount to settle and no enum spoke (Bokio returns totalAmount 0 for
  invoices older than its register: a zero balance beside a zero total is not a payment). The caller decides a
  kreditfaktura first (NOTHING_SETTLED)."""
  if lifecycle_status == "cancelled":
    return NOTHING_SETTLED
  balance = _trusted_balance(payment_status, total)
  settled = bool(payment_status.get("paid")) or lifecycle_status == "paid" or (balance <= 0 and total > 0 and payment_status.get("source") != "enum")
  paid_amount = total if settled else max(_ZERO, round_ore(to_double(total) - to_double(balance)))
  partial = 0 < paid_amount < total
  status: Literal["paid", "partially_paid"] | None = None
  if lifecycle_status != "credited":
    status = "paid" if settled else "partially_paid" if partial else None
  return InvoiceSettlement(
    status=status,
    paid_amount=paid_amount,
    remaining_amount=_ZERO if settled else max(_ZERO, balance),
    paid_at=(payment_status.get("lastPaymentDate") or None) if settled else None,
  )
