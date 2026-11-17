"""Sync one Enable Banking account's booked transactions (port of src/extensions/general/enable-banking/lib/sync.ts,
banking.api.01 in progress)."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession


async def sync_account_transactions(
  session: AsyncSession,
  company_id: str,
  user_id: str,
  connection_id: str,
  account: dict[str, Any],
  from_date: str,
  to_date: str,
  ingest: Any = None,
  sync_options: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """syncAccountTransactions: `{imported, duplicates, errors, returnedMinBookingDate?, returnedMaxBookingDate?,
  requestedFromDate, effectiveFromDate?, historyNarrowed}`."""
  raise NotImplementedError("banking.api.01: sync.ts is not ported yet")
