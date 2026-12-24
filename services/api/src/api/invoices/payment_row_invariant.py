"""src/lib/invoices/payment-row-invariant.ts: the source types of the vouchers that settle a customer invoice, which the
payment history reads (check_invoice_payment_row_invariant lists the same two)."""

PAYMENT_VOUCHER_SOURCE_TYPES = ("invoice_paid", "invoice_cash_payment")
"""What settle_invoice_payment books for a "Markera som betald" or a Stripe settlement."""
