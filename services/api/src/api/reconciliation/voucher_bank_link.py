"""A posted verifikat meets the open bank rows of its bank-fed accounts (src/lib/reconciliation/voucher-bank-link.ts).

Stubs (PLAN 4.10), needed by platform.tests.04 (tests/integrity/test_pg_booking_links_other_account_row.py), whose
booking doors (categorize, bulk book) call linkOtherAccountRows, and by bookkeeping.delta.03's verifikat routes;
reconciliation.api.05 ports the file.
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


async def link_open_bank_rows_to_voucher(session: Any, company_id: UUID | str, user_id: UUID | str, voucher: Mapping[str, Any], log: Any) -> dict[str, int]:
  """linkOpenBankRowsToVoucher: a posted typed verifikat ({journalEntryId, entryDate, lines}) meets the open bank rows
  of its ledger accounts. Non-raising stub, needed by bookkeeping.delta.03's commit route: it answers what the TS
  answers when its matcher fails (nothing linked), so the commit it rides on never fails because of it."""
  return {"linked": 0, "suggested": 0}


async def link_open_bank_rows_to_corrected_voucher(
  session: Any, company_id: UUID | str, user_id: UUID | str, journal_entry_id: str, log: Any
) -> dict[str, int]:
  """linkOpenBankRowsToCorrectedVoucher: a rättelse, or a verifikat on a moved date, meets the open bank rows it now
  books. Non-raising stub, needed by bookkeeping.delta.03's correct, correct-metadata and recordate routes: it answers
  what the TS answers when its read or matcher fails (nothing linked)."""
  return {"linked": 0, "suggested": 0}
