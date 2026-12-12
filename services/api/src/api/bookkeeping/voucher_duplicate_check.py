"""Booking-time duplicate detection for a verifikat (src/lib/bookkeeping/voucher-duplicate-check.ts).

Stub (PLAN 4.10), needed by bookkeeping.delta.03's voucher warnings guard, which logs a failed detection and
continues, as the TS did; bookkeeping.api.16 ports it.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from api.common.port_stub import PortStub


async def detect_voucher_duplicates(
  session: Any,
  company_id: UUID | str,
  input: Mapping[str, Any],  # noqa: A002 (the TS name)
  *,
  exclude_journal_entry_id: str | None = None,
) -> list[dict[str, Any]]:
  """detectVoucherDuplicates: POSSIBLE_DUPLICATE_VOUCHER / BANK_MOVEMENT_ALREADY_BOOKED warnings for `input`."""
  raise PortStub("src/lib/bookkeeping/voucher-duplicate-check.ts:detectVoucherDuplicates")
