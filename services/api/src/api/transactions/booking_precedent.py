"""The earlier bookings of a counterparty (src/lib/transactions/booking-precedent.ts, and the booking_precedents RPC of
migration 20261123193100, python_service).

Stub (PLAN 4.10), needed by platform.tests.04 (tests/integrity/test_pg_booking_precedents.py); banking.api.18 ports it
with booking-precedent.ts.
"""

from datetime import date
from typing import Any
from uuid import UUID

from api.common.port_stub import PortStub


async def booking_precedents(session: Any, company_id: UUID, names: list[str], from_date: date, per_counterparty: int | None = 20) -> dict[str, Any]:
  """The RPC's jsonb answer `{names: {text: key}, bookings: {key: [{transaction_id, date, amount, journal_entry_id,
  settlement_ledger, lines: [{account, debit, credit}]}]}}`: the company's bank rows of each counterparty key, booked by
  a posted verifikat that is not a storno, dated from `from_date`, newest first, at most `per_counterparty` (1..50)."""
  raise PortStub("supabase/migrations/20261123193100_booking_precedents.sql:booking_precedents")
