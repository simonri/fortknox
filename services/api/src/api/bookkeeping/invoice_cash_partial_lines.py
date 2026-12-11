"""buildInvoiceCashPartialLines of src/lib/bookkeeping/invoice-lines.ts (new at the pin; bookkeeping.delta.21 ports it
into api.bookkeeping.invoice_lines next to build_invoice_cash_lines and removes this module).

Stub (PLAN 4.10), needed by platform.tests.05 (tests/integrity/test_pg_cash_partial_installments.py). A module of its
own so the stub does not collide with the delta's edit of invoice_lines.py.
"""

from collections.abc import Mapping
from typing import Any

from api.common.port_stub import PortStub


def build_invoice_cash_partial_lines(
  invoice: Mapping[str, Any],
  entity_type: str,
  installment: Mapping[str, Any],
  customer_name: str | None,
  settlement_account_number: str,
) -> dict[str, Any]:
  """One kontantmetoden installment ({prior_paid, amount}) of a customer invoice as a verifikat: `{ok: True,
  description, lines, paid_after, settles, recognised_before}`, the settlement account debited with what arrived and
  each revenue and moms line credited with its cumulative pro-rata share (the last installment takes the rest), or
  `{ok: False, reason}` (cashProRataUnsupportedReason, 'invalid_amount', 'lines_do_not_match_total')."""
  raise PortStub("src/lib/bookkeeping/invoice-lines.ts:buildInvoiceCashPartialLines")
