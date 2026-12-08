"""Supplier invoices' answer to the payment side's "which invoices may not be paid yet?" (port of
src/lib/composition/payment-attest-gate.ts; contract api.transactions.payments.attest_gate)."""

from api.supplier_invoices import attest_policy_read
from api.transactions.payments.attest_gate import PaymentAttestGate

PAYMENT_ATTEST_GATE = PaymentAttestGate(
  id="supplier-invoice-attest-policy",
  module="supplier-invoices",
  blocked_invoice_ids=lambda session, company_id, invoice_ids: attest_policy_read.load_attest_blocked_invoice_ids(session, company_id, invoice_ids),
  attests_supplier_invoices=lambda session, company_id: attest_policy_read.load_company_attests_supplier_invoices(session, company_id),
)
