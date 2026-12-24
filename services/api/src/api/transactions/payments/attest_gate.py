"""The attest gate (src/lib/payments/attest-gate.ts): which supplier invoices a payment must leave out because the company's
attest policy requires attest for them and it has not been given (attest_required, batch_eligibility.py), and whether the company
attests supplier invoices at all (the unattested warning). The payment file (batch_service.py) and the bank payment preparation
(order_prepare.py) both ask it before they pay.

The policy is supplier invoices' own rule (api.supplier_invoices.attest_policy_read) and payments sits below that block, so this
file is payments' side of the contract and imports nothing of it: the gate itself is wired in
api.common.composition.payment_attest_gate, which both paths import.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PaymentAttestGate:
  id: str
  """Stable, kebab-case."""
  module: str
  """The module that owns the rule the gate reads (api.companies.modules.manifest)."""
  blocked_invoice_ids: Callable[..., Awaitable[set[str]]]
  """blocked_invoice_ids(session, company_id, invoice_ids) -> the invoices among them that payment must leave out; empty when the
  policy asks for nothing. Raises when it cannot tell: payment must not read "no attest needed" from a failed read."""
  attests_supplier_invoices: Callable[..., Awaitable[bool]]
  """attests_supplier_invoices(session, company_id) -> whether the company has an attest step for supplier invoices at all:
  faktureringsmetoden with the attest policy on. Elsewhere nothing waits for attest, so payment does not warn that an invoice is
  not attested. A failed read answers true: the warning never blocks."""
