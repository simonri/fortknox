"""A posted verifikat meets the open bank rows of its bank-fed accounts (src/lib/reconciliation/voucher-bank-link.ts).

Stub (PLAN 4.10), needed by platform.tests.04 (tests/integrity/test_pg_booking_links_other_account_row.py), whose
booking doors (categorize, bulk book) call linkOtherAccountRows; reconciliation.api.05 ports the file.
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from api.common.port_stub import PortStub


async def link_other_account_rows(
  session: Any, company_id: UUID | str, user_id: UUID | str, voucher: Mapping[str, Any], booked_accounts: Sequence[str], log: Any
) -> dict[str, Any]:
  """linkOtherAccountRows: the bank matcher for `voucher` on its lines outside `booked_accounts` (the booked rows' own
  ledger accounts): an exact amount on the same day links, a rival leaves the row for a person."""
  raise PortStub("src/lib/reconciliation/voucher-bank-link.ts:linkOtherAccountRows")
