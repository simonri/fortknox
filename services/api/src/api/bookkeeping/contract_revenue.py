"""The pågående-arbeten booking (K3 kapitel 23): the commit_contract_revenue and contract_revenue_register_balances
RPCs (migrations 20261027180109_contract_revenue.sql and 20261108174501_contract_revenue_bookings.sql; db_objects:
bookkeeping, python_service; called by src/lib/bookkeeping/engine.ts commitContractRevenue and
src/lib/bokslut/pagaende-arbeten/posting.ts).

Stubs (PLAN 4.10), needed by platform.tests.06 (tests/integrity/test_pg_contract_revenue.py); bookkeeping ports them
with the engine's commitContractRevenue (the commit belongs in api.bookkeeping.engine, which numbers the voucher).
"""

from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from api.common.port_stub import PortStub


async def commit_contract_revenue(
  session: Any,
  company_id: UUID,
  entry_id: UUID,
  fiscal_period_id: UUID,
  booking: Any,
  actor_type: str | None = None,
  actor_label: str | None = None,
) -> int:
  """Post the year's adjustment draft on balansdagen through the engine's commit and record what it was computed from
  in contract_revenue_bookings, in one transaction; answers the voucher number. A signed-in caller must be able to
  write the company (42501). Refuses a malformed booking or a target outside its accounts (22023), a draft not on
  balansdagen (22023), a locked or closed year or a date behind the lock date (23514), a year not reported under K3
  (PT409 CONTRACT_REVENUE_NOT_K3), a later year's standing booking (PT409 CONTRACT_REVENUE_LATER_YEAR_BOOKED), a
  register that changed since, another method or account than the settings (PT409 CONTRACT_REVENUE_STALE) and a draft
  line outside the booking's accounts (23514)."""
  raise PortStub("supabase/migrations/20261108174501_contract_revenue_bookings.sql:commit_contract_revenue")


async def contract_revenue_register_balances(session: Any, company_id: UUID, as_of: date) -> dict[str, Decimal]:
  """What the register's own verifikat (contract_revenue_entry_ids) hold per account on `as_of`, debit positive: the
  base the next adjustment is computed from, never a balance the register did not book."""
  raise PortStub("supabase/migrations/20261108174501_contract_revenue_bookings.sql:contract_revenue_register_balances")
