"""The bank rows beside an underlag (src/lib/documents/underlag-bank-candidates.ts).

Stub (PLAN 4.10), needed by bookkeeping.delta.11 (foreign-amount-to-ore's underlag case); documents.api.06 ports it.
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from api.common.port_stub import PortStub


def underlag_total_sek(facts: Mapping[str, Any], fx_rate: Any) -> Decimal | None:
  """The underlag's total in kronor: the SEK total, or total x fx_rate in whole öre; None without a total or rate."""
  raise PortStub("src/lib/documents/underlag-bank-candidates.ts:underlagTotalSek")
