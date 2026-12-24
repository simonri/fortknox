"""The warning codes check_bank_held_payments answers (port of src/lib/payments/orders/bank-held-codes.ts; the read itself is
signed-payment.ts, banking.api.15)."""

SIGNED_BANK_PAYMENT_WARNING = "SI_SIGNED_BANK_PAYMENT"
"""A payment, signed or being signed, that the bank still makes on its date."""
UNSIGNED_BANK_PAYMENT_WARNING = "SI_UNSIGNED_BANK_PAYMENT"
"""An unsigned payment the bank holds: it never executes, and the status sync asks the bank to cancel it."""
BANK_PAYMENT_CHECK_FAILED_WARNING = "SI_BANK_PAYMENT_CHECK_FAILED"
"""The orders could not be read: nobody can say whether the bank holds a payment."""
