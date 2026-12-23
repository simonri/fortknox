"""Port of src/lib/transactions/__tests__/bank-link.parity.test.ts (4): the two "link a bank row to a verifikat"
doors, manual_link (api.reconciliation.bank_reconciliation) and link_transaction_to_journal_entry
(api.transactions.link_journal_entry).

At the pin both run the bank link core (src/lib/transactions/bank-link.ts, banking.api.18): on the same rows they must
accept and refuse the same pairs, and write the same pointer. The TS queued one mock per door; here both doors run on
the same real rows, each inside a savepoint that is rolled back. The cases the doors do not meet yet are strict
behind_pin on the door that lags, so the chunk that brings it to the pin removes the mark.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.models.user import User
from api.reconciliation.bank_reconciliation import manual_link
from api.tests.banking.conftest import insert_bank_connection, replica
from api.tests.fixtures.pg import Seeded, insert_fiscal_period
from api.tests.port_manifest import behind_pin
from api.tests.reconciliation.rows import bank_lines, cash_account, entry, junction, transaction
from api.transactions.link_journal_entry import link_transaction_to_journal_entry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

D = date(2026, 9, 2)
IBAN = "SE4550000000058398257466"


def manual_door(reason: str) -> pytest.MarkDecorator:
  return behind_pin("files", "src/lib/reconciliation/bank-reconciliation.ts", reason)


def link_door(reason: str) -> pytest.MarkDecorator:
  return behind_pin("files", "src/lib/transactions/link-journal-entry.ts", reason)


@pytest_asyncio.fixture
async def seeded(session: AsyncSession, company: UUID, user: User) -> Seeded:
  return Seeded(user.id, company, await insert_fiscal_period(session, user.id, company))


@dataclass(frozen=True)
class Case:
  """`codes`: manualLink's code, and linkTransactionToJournalEntry's, for the same refusal; None when both link."""

  codes: tuple[str, str] | None
  row: dict[str, Any] = field(default_factory=dict)
  entry: dict[str, Any] = field(default_factory=dict)
  account: str = "1930"
  missing_entry: bool = False
  # A bank_line junction row on another verifikat (the row is already split).
  split: bool = False
  # Another row holds the verifikat's whole bank leg (GitHub #3507).
  consumed: bool = False


@dataclass(frozen=True)
class Door:
  outcome: dict[str, Any]
  before: dict[str, Any]
  after: dict[str, Any]


async def row_of(session: AsyncSession, tx_id: UUID) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM transactions WHERE id = :t"), {"t": tx_id})).mappings().one())


async def through(session: AsyncSession, tx_id: UUID, door: Callable[[], Awaitable[dict[str, Any]]]) -> Door:
  before = await row_of(session, tx_id)
  savepoint = await session.begin_nested()
  outcome = await door()
  after = await row_of(session, tx_id)
  await savepoint.rollback()
  return Door(outcome, before, after)


async def both_doors(session: AsyncSession, s: Seeded, tx_id: UUID, je: UUID, account: str = "1930") -> tuple[Door, Door]:
  params = {"transactionId": str(tx_id), "journalEntryId": str(je)}
  manual = await through(session, tx_id, lambda: manual_link(session, s.company_id, str(tx_id), str(je), s.user_id, account))
  linked = await through(session, tx_id, lambda: link_transaction_to_journal_entry(session, s.user_id, s.company_id, params))
  return manual, linked


async def seed(session: AsyncSession, s: Seeded, c: Case) -> tuple[UUID, UUID]:
  """A free row of -800 SEK without a cash account, and a verifikat crediting 800 on `c.account`."""
  columns = dict(c.entry)
  status = columns.pop("status", "posted")
  je = uuid4()
  if not c.missing_entry:
    je = await entry(session, s, 7, bank_lines(-800, c.account), on=D, status="draft" if status == "draft" else "posted", **columns)
  if status == "reversed":
    async with replica(session):
      await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": je})
  tx_id = await transaction(session, s, -800, D, description="Hyra", **c.row)
  if c.split:
    await junction(session, s, tx_id, await entry(session, s, 8, bank_lines(-800), on=D), -800)
  if c.consumed:
    await junction(session, s, await transaction(session, s, -800, D), je, -800)
  return tx_id, je


NO_BANK_LINE = Case(codes=("NOT_SETTLED", "BANK_ANCHOR_SETTLEMENT_CHANGED"), account="1940")

OPENING_OR_STORNO = "an opening balance or a storno is refused by the trigger at the write, not by name"
BANK_LEG = "the room left on the verifikat's bank leg is not read"

CASES = [
  pytest.param(
    Case(codes=None),
    marks=link_door("the link leaves reconciliation_method NULL (PH 194)"),
    id="a free row and a verifikat with a line on 1930",
  ),
  pytest.param(
    Case(codes=("TRANSACTION_IGNORED", "LINK_TX_TX_IGNORED"), row={"is_ignored": True}),
    marks=link_door("an ignored row is refused by the CHECK at the write, not by name"),
    id="an ignored row",
  ),
  pytest.param(NO_BANK_LINE, id="a verifikat with no line on the row's bank account"),
  pytest.param(Case(codes=("ENTRY_REVERSED", "LINK_TX_JE_NOT_POSTED"), entry={"status": "reversed"}), id="a reversed verifikat"),
  pytest.param(
    Case(codes=("ENTRY_NOT_BANK_MOVEMENT", "LINK_TX_JE_NOT_BANK_MOVEMENT"), entry={"source_type": "opening_balance"}),
    marks=[manual_door(OPENING_OR_STORNO), link_door(OPENING_OR_STORNO)],
    id="an opening balance: it predates the feed",
  ),
  pytest.param(
    Case(codes=("ENTRY_NOT_BANK_MOVEMENT", "LINK_TX_JE_NOT_BANK_MOVEMENT"), entry={"source_type": "storno"}),
    marks=[manual_door(OPENING_OR_STORNO), link_door(OPENING_OR_STORNO)],
    id="a storno: it cancels a verifikat",
  ),
  pytest.param(Case(codes=("ENTRY_NOT_POSTED", "LINK_TX_JE_NOT_POSTED"), entry={"status": "draft"}), id="a draft"),
  pytest.param(Case(codes=("ENTRY_NOT_FOUND", "LINK_TX_JE_NOT_FOUND"), missing_entry=True), id="a missing verifikat"),
  pytest.param(
    Case(codes=("TRANSACTION_ALREADY_LINKED", "LINK_TX_TX_ALREADY_LINKED"), split=True),
    id="a row already split over verifikat (bank_line junction rows)",
  ),
  pytest.param(
    Case(codes=("VOUCHER_BANK_LEG_CONSUMED", "VOUCHER_BANK_LEG_CONSUMED"), consumed=True),
    marks=[manual_door(BANK_LEG), link_door(BANK_LEG)],
    id="a verifikat whose bank leg another row already holds in full (GitHub #3507)",
  ),
]


class TestBankLinkParity:
  @pytest.mark.parametrize("c", CASES)
  async def test_case(self, session: AsyncSession, seeded: Seeded, c: Case) -> None:
    tx_id, je = await seed(session, seeded, c)
    manual, linked = await both_doors(session, seeded, tx_id, je)

    if c.codes is None:
      assert manual.outcome == {"success": True}
      assert linked.outcome["ok"] is True
      # Both doors link a verifikat that already existed, so both record a reconciliation link: the duplicate
      # dialog's door left the method NULL and its links could not be unlinked (PH 194).
      for door in (manual, linked):
        assert (door.after["journal_entry_id"], door.after["is_business"], door.after["reconciliation_method"]) == (je, True, "manual")
      return

    assert (manual.outcome["success"], manual.outcome.get("code")) == (False, c.codes[0])
    assert (linked.outcome["ok"], linked.outcome.get("code")) == (False, c.codes[1])
    assert manual.after == manual.before
    assert linked.after == linked.before

  @link_door("a dry run does not check the verifikat's bank line")
  async def test_a_dry_run_of_link_transaction_to_journal_entry_refuses_the_voucher_with_no_bank_line_too(self, session: AsyncSession, seeded: Seeded) -> None:
    tx_id, je = await seed(session, seeded, NO_BANK_LINE)
    params = {"transactionId": str(tx_id), "journalEntryId": str(je)}
    door = await through(session, tx_id, lambda: link_transaction_to_journal_entry(session, seeded.user_id, seeded.company_id, params, dry_run=True))
    assert (door.outcome["ok"], door.outcome.get("code")) == (False, "BANK_ANCHOR_SETTLEMENT_CHANGED")
    assert door.after == door.before

  @link_door("the sibling ledgers of the row's account are not read (#1643)")
  async def test_both_doors_move_a_row_to_the_live_sibling_ledger_its_verifikat_is_booked_on_1643(self, session: AsyncSession, seeded: Seeded) -> None:
    # The row sits on an orphaned reconnect row (1931); the verifikat books the live ledger of the same physical
    # account (1940).
    connection = await insert_bank_connection(session, seeded.company_id, seeded.user_id)
    orphan = await cash_account(session, seeded.company_id, "1931", iban=IBAN, enabled=False)
    live = await cash_account(session, seeded.company_id, "1940", iban=IBAN, bank_connection_id=connection)
    je = await entry(session, seeded, 7, bank_lines(-800, "1940"), on=D)
    tx_id = await transaction(session, seeded, -800, D, cash_account_id=orphan)

    manual, linked = await both_doors(session, seeded, tx_id, je, "1931")

    assert manual.outcome == {"success": True}
    assert linked.outcome["ok"] is True
    for door in (manual, linked):
      assert (door.after["journal_entry_id"], door.after["cash_account_id"]) == (je, live)

  async def test_both_doors_put_a_row_back_on_the_verifikat_booked_from_it_as_its_booking_ph_194(self, session: AsyncSession, seeded: Seeded) -> None:
    # A row whose pointer was lost, linked again to its own categorization verifikat: koppla-bort must keep refusing
    # it (storno is the way out).
    tx_id = await transaction(session, seeded, -800, D)
    je = await entry(session, seeded, 7, bank_lines(-800), on=D)
    async with replica(session):
      await session.execute(text("UPDATE journal_entries SET source_type = 'bank_transaction', source_id = :t WHERE id = :id"), {"t": tx_id, "id": je})

    manual, linked = await both_doors(session, seeded, tx_id, je)

    assert manual.outcome == {"success": True}
    assert linked.outcome["ok"] is True
    for door in (manual, linked):
      assert (door.after["journal_entry_id"], door.after["reconciliation_method"]) == (je, None)
