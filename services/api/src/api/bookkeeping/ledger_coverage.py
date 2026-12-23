"""How far the books already hold a feed connector's money (port of src/lib/bookkeeping/ledger-coverage.ts).

A backfill moves a connector's cursor back to a chosen day and brings every row from there into the inbox (Stripe) or onto
the Orders page (Shopify, WooCommerce, Zettle) as unbooked. Before the connection existed the company kept those books
another way, and a row from a period that is already booked is not new money: booking it again counts the same sale twice.
The external_id dedup cannot see that, because a voucher made outside the feed has no external_id.

Two kinds of voucher say the books already hold the money:

- the migrated ledger (fetch_migration_coverage_end): every affärshändelse up to the last imported voucher is in it, on
  whatever account the old system used;
- a hand-entered voucher on the connector's settlement account, such as a samlingsverifikat for a range of Stripe sales on
  1686. Counted even when a feed row was later linked to it: linking does not make it a feed booking.

A voucher the booking of a feed row created (bank_transaction), an invoice payment or a single booked order is one
movement, not the period, and is left out. So is a samlingsverifikat bulk book created over bank or feed rows: it is
source_type 'manual', but it books exactly the rows its bank_booking_context names, which the feed's external_id dedup
already sees. bank_booking_context is fixed when the voucher is made (guard_bank_booking_context), so a feed row linked to
a hand-entered voucher later leaves it '[]' and counted.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, TypedDict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import entry_lines, migration_coverage_end
from api.bookkeeping.voucher_series_resolver import format_voucher

type LedgerCoverageSource = Literal["migrated_ledger", "manual_voucher"]
"""The kind of voucher that says the books already hold a day."""


class CoveringVoucher(TypedDict):
  journal_entry_id: str
  voucher_label: str


@dataclass(frozen=True, slots=True)
class LedgerCoverage:
  through: str
  """The latest day on or after `from_day` that the books already hold."""
  source: LedgerCoverageSource
  """What is dated that day: the migrated ledger's last imported voucher, or a hand-entered voucher on the settlement
  account. On a tie the hand-entered one, which can be named."""
  voucher: CoveringVoucher | None = None
  """The hand-entered voucher dated `through`, when it is the source. It sets the day; an earlier one may be the voucher
  that holds an earlier row."""


async def ledger_coverage(session: AsyncSession, company_id: UUID | str, settlement_accounts: Sequence[str], from_day: str) -> LedgerCoverage | None:
  """ledgerCoverage: how far the books already hold the money from `from_day` on, and what says so, or None when nothing
  from `from_day` on is booked outside the feed. A refusal built on it names the day and its source.

  Raises when the hand-entered vouchers cannot be read: the caller must not guess the floor. The migration end reads a
  failure as "no migration", which leaves the backfill as it was before."""
  migrated_through = await migration_coverage_end.fetch_migration_coverage_end(session, company_id)
  hand_lines = (
    await entry_lines.fetch_entry_lines(
      session,
      entry_columns="entry_date, voucher_series, voucher_number",
      line_columns="account_number",
      filter_entries=lambda q: (
        q
        .eq("company_id", company_id)
        .eq("status", "posted")
        .eq("source_type", "manual")
        # Written by hand, not made to book bank or feed rows.
        .eq("bank_booking_context", "[]")
        .gte("entry_date", from_day)
      ),
      filter_lines=lambda q: q.in_("account_number", list(settlement_accounts)),
      attach_entries_as="journal_entry",
    )
    if settlement_accounts
    else []
  )

  latest = LedgerCoverage(migrated_through, "migrated_ledger") if migrated_through and migrated_through >= from_day else None
  for line in hand_lines:
    entry = line["journal_entry"]
    day = entry["entry_date"] if entry else None
    if not day:
      continue
    if latest is None or day > latest.through or (day == latest.through and latest.source == "migrated_ledger"):
      latest = LedgerCoverage(day, "manual_voucher", {"journal_entry_id": entry["id"], "voucher_label": format_voucher(entry)})
  return latest


async def ledger_covered_through(session: AsyncSession, company_id: UUID | str, settlement_accounts: Sequence[str], from_day: str) -> str | None:
  """ledgerCoveredThrough: the day alone, what the backfill floor needs."""
  coverage = await ledger_coverage(session, company_id, settlement_accounts, from_day)
  return coverage.through if coverage else None
