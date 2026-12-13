"""Stub (PLAN 4.10): sekBookedSettlement of src/lib/invoices/voucher-matching-shared.ts, added upstream after the old
pin; invoicing ports it with that file's delta row."""

from collections.abc import Mapping, Sequence
from typing import Any

from api.common.port_stub import PortStub


def sek_booked_settlement(side_lines: Sequence[Mapping[str, Any]], invoice_currency: str, exchange_rate: Any, remaining_amount: float) -> dict[str, Any]:
  """Whether a voucher's settlement side, booked in SEK, can settle a foreign invoice: counted per line as the RPC
  does, and the SEK total within 10 % of remaining x rate. Returns {eligible, ...}."""
  raise PortStub("src/lib/invoices/voucher-matching-shared.ts:sekBookedSettlement")
