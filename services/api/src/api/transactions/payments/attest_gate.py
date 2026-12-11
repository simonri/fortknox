"""The payment side's plug-in point for the attest policy (src/lib/payments/attest-gate.ts).

Typed stub (RULINGS 1), copied by platform.api.09 because api.common.composition.payment_attest_gate implements it
before banking.api.13 ports the contract file; that chunk fills this module and closes the stubs row.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PaymentAttestGate:
  id: str
  module: str
  """The lib/modules id of the block that answers (Accounted's module ids, verbatim)."""
  blocked_invoice_ids: Callable[..., Awaitable[set[str]]]
  """blocked_invoice_ids(session, company_id, invoice_ids) -> the ids the policy keeps from being paid."""
  attests_supplier_invoices: Callable[..., Awaitable[bool]]
  """attests_supplier_invoices(session, company_id) -> whether the company attests at all."""
