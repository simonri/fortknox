"""Supplier invoices' attest policy (src/lib/supplier-invoices/attest-policy.ts).

Stub (PLAN 4.10), needed by bookkeeping.delta.11 (foreign-amount-to-ore's attest-limit case); purchasing.api.09 ports it.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.common.port_stub import PortStub


def invoice_total_sek(invoice: Mapping[str, Any]) -> Decimal | None:
  """The invoice total in kronor the attest limits compare against: total_sek, the SEK total, or total x
  exchange_rate in decimals; None without a usable rate."""
  raise PortStub("src/lib/supplier-invoices/attest-policy.ts:invoiceTotalSek")
